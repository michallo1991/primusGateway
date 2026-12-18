"""Deterministic SillyTavern simulator for the optional live ST module.

This backend is explicitly for tests and local demos.  It does not connect to
SillyTavern, a browser or any model provider: generation uses a deterministic
local function and an in-memory state representing ST's native chats.  The
module under test uses the same driver interface as the real CDP backend, so
idempotency, timeout, cancellation, restart and validation-hook behaviour can
be checked without launching SillyTavern or making paid model calls.
"""
import copy
import time

from .core import ToolError

DEFAULT_PROFILES = [
    {"id": "default-user", "name": "Default user", "kind": "user", "active": True},
    {"id": "second-user", "name": "Second user", "kind": "user", "active": False},
    {"id": "sim-connection", "name": "Simulated connection", "kind": "connection",
     "active": True, "api": "openai", "model": "sim-deterministic"},
]


def default_model(messages, generation_id):
    last_user = next((message["text"] for message in reversed(messages)
                      if message["role"] == "user"), "")
    return "Simulated reply to: " + last_user


def default_state():
    return {
        "profiles": copy.deepcopy(DEFAULT_PROFILES),
        "sessions": {
            "Hero::intro": {
                "character": "Hero", "chat": "intro",
                "messages": [{"role": "assistant", "name": "Hero",
                              "text": "Hello, traveler.", "extra": {}}],
            },
            "Hero::second": {
                "character": "Hero", "chat": "second",
                "messages": [{"role": "assistant", "name": "Hero",
                              "text": "A second session.", "extra": {}}],
            },
            "Mentor::intro": {
                "character": "Mentor", "chat": "intro",
                "messages": [{"role": "assistant", "name": "Mentor",
                              "text": "Welcome to the archive.", "extra": {}}],
            },
        },
        "active_session": None,
        "active_generation": None,
        "attempts": {},
        "model_calls": 0,
    }


def _session_key(character, chat):
    return str(character) + "::" + str(chat)


class SimulatedSillyTavern:
    """In-memory driver with the same boundary as the real CDP controller."""

    driver_name = "simulator"

    def __init__(self, *, state=None, model=None, delay=0.0, validator=None,
                 quarantine_reply=False):
        self.state = state if state is not None else default_state()
        self.model = model or default_model
        self.delay = max(0.0, float(delay))
        self.validator = validator
        self.quarantine_reply = bool(quarantine_reply)
        self.available = True
        self.closed = False

    # -- helpers --------------------------------------------------------

    def _require_available(self):
        if not self.available:
            raise ToolError("st_unavailable")

    def _active_record(self):
        self._require_available()
        key = self.state.get("active_session")
        if not key or key not in self.state["sessions"]:
            raise ToolError("no_session")
        return key, self.state["sessions"][key]

    @staticmethod
    def _identity(key, record):
        return {"character": record["character"], "chat": record["chat"]}

    def _view_message(self, index, message):
        extra = message.get("extra") if isinstance(message.get("extra"), dict) else {}
        marker = extra.get("primusGateway")
        gateway = {}
        if isinstance(marker, dict):
            for key in ("message_id", "generation_id", "turn_id", "turn_status"):
                value = marker.get(key)
                if isinstance(value, str):
                    gateway[key] = value[:128]
            if isinstance(marker.get("approved_at"), int):
                gateway["approved_at"] = marker["approved_at"]
        return {
            "index": index,
            "role": message.get("role", "assistant"),
            "name": message.get("name", ""),
            "text": message.get("text", ""),
            "gateway": gateway,
            "quarantined": bool(extra.get("primusQuarantine")),
        }

    def _marker_messages(self, record, predicate):
        for index, message in enumerate(record["messages"]):
            marker = (message.get("extra") or {}).get("primusGateway")
            if isinstance(marker, dict) and predicate(marker):
                return index, message, marker
        return None

    def _result_from_marker(self, key, record, index, message, marker):
        turn_status = marker.get("turn_status", "pending_approval")
        if turn_status == "blocked":
            status = "blocked"
        elif turn_status == "approved":
            status = "approved"
        elif turn_status == "pending_approval":
            status = "pending_approval"
        else:
            status = "failed"
        reply = None
        if message.get("role") == "assistant":
            reply = self._view_message(index, message)
        return {
            "session": self._identity(key, record),
            "generation_id": marker.get("generation_id"),
            "turn_id": marker.get("turn_id"),
            "status": status,
            "reply": reply,
            "reply_index": index if reply else None,
        }

    def _advance(self, now=None):
        """Complete a simulated generation once its deterministic delay passed."""
        now = time.monotonic() if now is None else now
        gen_id = self.state.get("active_generation")
        if not gen_id:
            return
        attempt = self.state["attempts"].get(gen_id)
        if not attempt or attempt.get("status") != "generating":
            self.state["active_generation"] = None
            return
        if attempt.get("cancelled"):
            attempt["status"] = "cancelled"
            self.state["active_generation"] = None
            return
        if now < attempt["ready_at"]:
            return
        session_key = attempt["session_key"]
        session = self.state["sessions"][session_key]
        marker = {
            "generation_id": gen_id,
            "turn_id": attempt["turn_id"],
            "turn_status": "blocked" if self.quarantine_reply else "pending_approval",
            "generated_by_gateway": True,
        }
        extra = {"primusGateway": marker}
        if self.quarantine_reply:
            extra["primusQuarantine"] = True
        session["messages"].append({
            "role": "assistant",
            "name": session["character"],
            "text": attempt["reply_text"],
            "extra": extra,
        })
        attempt["reply_index"] = len(session["messages"]) - 1
        attempt["status"] = "blocked" if self.quarantine_reply else "pending_approval"
        self.state["active_generation"] = None

    def _wait(self, gen_id, timeout):
        timeout = max(0.0, float(timeout))
        deadline = time.monotonic() + timeout
        while True:
            self._advance()
            attempt = self.state["attempts"].get(gen_id)
            if not attempt or attempt.get("status") != "generating":
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.02, remaining))

    def _generation_result(self, gen_id, key=None, record=None):
        attempt = self.state["attempts"].get(gen_id)
        if key is None:
            for candidate_key, candidate in self.state["sessions"].items():
                marker = self._marker_messages(
                    candidate, lambda item: item.get("generation_id") == gen_id)
                if marker:
                    key, record = candidate_key, candidate
                    index, message, gw = marker
                    return self._result_from_marker(key, record, index, message, gw), index, message
        if key is None:
            return None, None, None
        marker = self._marker_messages(
            record, lambda item: item.get("generation_id") == gen_id)
        if marker:
            index, message, gw = marker
            return self._result_from_marker(key, record, index, message, gw), index, message
        if attempt:
            status = attempt.get("status", "failed")
            if status == "generating":
                status = "generating"
            elif status not in ("cancelled", "blocked", "failed"):
                status = "failed"
            return ({
                "session": self._identity(key, record),
                "generation_id": gen_id,
                "turn_id": attempt.get("turn_id"),
                "status": status,
                "reply": None,
                "reply_index": None,
            }, None, None)
        return None, None, None

    # -- driver boundary ------------------------------------------------

    def health(self):
        self._require_available()
        return {
            "available": True,
            "driver": self.driver_name,
            "session_open": bool(self.state.get("active_session")),
        }

    def list_profiles(self):
        self._require_available()
        return [dict(profile) for profile in self.state["profiles"]]

    def list_sessions(self):
        self._require_available()
        active = self.state.get("active_session")
        result = []
        for key in sorted(self.state["sessions"]):
            record = self.state["sessions"][key]
            result.append({
                "character": record["character"],
                "chat": record["chat"],
                "active": key == active,
                "messages": len(record["messages"]),
            })
        return result

    def open_session(self, character, chat):
        self._require_available()
        self._advance()
        if self.state.get("active_generation"):
            raise ToolError("generation_in_progress")
        key = _session_key(character, chat)
        record = self.state["sessions"].get(key)
        if record is None:
            raise ToolError("session_not_found")
        self.state["active_session"] = key
        return {
            "session": self._identity(key, record),
            "history_count": len(record["messages"]),
        }

    def read_history(self, offset, limit):
        self._require_available()
        self._advance()
        key, record = self._active_record()
        messages = record["messages"]
        total = len(messages)
        page = [self._view_message(index, messages[index])
                for index in range(offset, min(total, offset + limit))]
        return {
            "session": self._identity(key, record),
            "messages": page,
            "total": total,
            "offset": offset,
        }

    def prepare_context(self):
        self._require_available()
        self._advance()
        key, record = self._active_record()
        messages = [{"role": "system",
                     "content": "SillyTavern session %s/%s with character %s."
                                % (record["character"], record["chat"], record["character"])}]
        for message in record["messages"]:
            messages.append({
                "role": message["role"],
                "content": message.get("text", ""),
            })
        return {
            "session": self._identity(key, record),
            "character": record["character"],
            "user": "User",
            "format": "chat_messages",
            "messages": messages,
            "history_count": len(record["messages"]),
        }

    def send_message(self, text, message_id):
        self._require_available()
        self._advance()
        key, record = self._active_record()
        if self.state.get("active_generation"):
            raise ToolError("generation_in_progress")
        existing = self._marker_messages(
            record, lambda item: item.get("message_id") == message_id)
        if existing:
            index, message, _marker = existing
            return {
                "session": self._identity(key, record),
                "message": self._view_message(index, message),
                "history_count": len(record["messages"]),
                "already_present": True,
            }
        last = record["messages"][-1] if record["messages"] else None
        if last and last.get("role") == "assistant":
            marker = (last.get("extra") or {}).get("primusGateway") or {}
            if marker.get("turn_status") == "pending_approval":
                raise ToolError("turn_not_approved")
        if self.validator is not None:
            outcome = self.validator("send", {
                "session": self._identity(key, record),
                "message_id": message_id,
                "text": text,
            })
            if outcome == "block":
                raise ToolError("message_blocked")
        record["messages"].append({
            "role": "user",
            "name": "User",
            "text": text,
            "extra": {"primusGateway": {
                "message_id": message_id,
                "turn_status": "message_sent",
            }},
        })
        index = len(record["messages"]) - 1
        return {
            "session": self._identity(key, record),
            "message": self._view_message(index, record["messages"][index]),
            "history_count": len(record["messages"]),
            "already_present": False,
        }

    def generate(self, generation_id, timeout):
        self._require_available()
        self._advance()
        key, record = self._active_record()
        existing = self._marker_messages(
            record, lambda item: item.get("generation_id") == generation_id)
        if existing:
            attempt = self.state["attempts"].get(generation_id)
            if attempt and attempt.get("status") == "generating":
                self._wait(generation_id, timeout)
                self._advance()
                result, _index, _message = self._generation_result(generation_id, key, record)
                return result
            index, message, marker = existing
            return self._result_from_marker(key, record, index, message, marker)
        attempt = self.state["attempts"].get(generation_id)
        if attempt:
            if attempt.get("status") == "generating":
                self._wait(generation_id, timeout)
                result, _index, _message = self._generation_result(generation_id, key, record)
                return result
            result, _index, _message = self._generation_result(generation_id, key, record)
            if result:
                return result
        if self.state.get("active_generation"):
            self._advance()
            if self.state.get("active_generation"):
                raise ToolError("generation_in_progress")
        last = record["messages"][-1] if record["messages"] else None
        if last is None or last.get("role") != "user":
            raise ToolError("message_required")
        if self.validator is not None:
            outcome = self.validator("generate", {
                "session": self._identity(key, record),
                "generation_id": generation_id,
                "messages": copy.deepcopy(record["messages"]),
            })
            if outcome == "block":
                attempt = {
                    "generation_id": generation_id,
                    "turn_id": "turn:" + generation_id,
                    "status": "blocked",
                    "session_key": key,
                    "reply_text": None,
                    "ready_at": 0.0,
                    "reply_index": None,
                    "cancelled": False,
                }
                self.state["attempts"][generation_id] = attempt
                last.setdefault("extra", {}).setdefault("primusGateway", {}).update({
                    "generation_id": generation_id,
                    "turn_id": attempt["turn_id"],
                    "turn_status": "blocked",
                })
                return {
                    "session": self._identity(key, record),
                    "generation_id": generation_id,
                    "turn_id": attempt["turn_id"],
                    "status": "blocked",
                    "reply": None,
                    "reply_index": None,
                }
        snapshot = [{"role": message.get("role", ""), "text": message.get("text", "")}
                    for message in record["messages"]]
        reply_text = self.model(snapshot, generation_id)
        if not isinstance(reply_text, str) or not reply_text:
            raise ToolError("model_failed")
        self.state["model_calls"] = self.state.get("model_calls", 0) + 1
        now = time.monotonic()
        attempt = {
            "generation_id": generation_id,
            "turn_id": "turn:" + generation_id,
            "status": "generating",
            "session_key": key,
            "reply_text": reply_text,
            "ready_at": now + self.delay,
            "reply_index": None,
            "cancelled": False,
        }
        self.state["attempts"][generation_id] = attempt
        self.state["active_generation"] = generation_id
        if self.delay == 0:
            self._advance(now)
        else:
            self._wait(generation_id, timeout)
        result, _index, _message = self._generation_result(generation_id, key, record)
        return result

    def read_response(self, generation_id, timeout):
        self._require_available()
        self._advance()
        if generation_id is None:
            active = self.state.get("active_generation")
            if active:
                generation_id = active
            else:
                found = None
                for candidate_key in sorted(self.state["sessions"]):
                    record = self.state["sessions"][candidate_key]
                    for index, message in enumerate(record["messages"]):
                        marker = (message.get("extra") or {}).get("primusGateway") or {}
                        if isinstance(marker, dict) and marker.get("generation_id"):
                            found = (candidate_key, record, index, message, marker)
                if found is None:
                    raise ToolError("no_response")
                generation_id = found[4]["generation_id"]
        if generation_id in self.state["attempts"] and timeout:
            self._wait(generation_id, timeout)
            self._advance()
        key, record = self._active_record()
        attempt = self.state["attempts"].get(generation_id)
        if attempt and attempt.get("status") == "generating":
            return {
                "session": self._identity(key, record),
                "generation_id": generation_id,
                "turn_id": attempt.get("turn_id"),
                "status": "generating",
                "reply": None,
                "reply_index": None,
            }
        result, index, message = self._generation_result(generation_id)
        if result is None:
            if attempt:
                return {
                    "session": self._identity(key, record),
                    "generation_id": generation_id,
                    "turn_id": attempt.get("turn_id"),
                    "status": attempt.get("status", "failed"),
                    "reply": None,
                    "reply_index": None,
                }
            raise ToolError("generation_not_found")
        reply = result.get("reply")
        if reply is not None:
            marker = (message.get("extra") or {}).get("primusGateway") or {}
            result["reply"] = {
                "index": index,
                "role": "assistant",
                "name": reply["name"],
                "text": reply["text"],
                "approved": marker.get("turn_status") == "approved",
                "pending_approval": marker.get("turn_status") == "pending_approval",
                "quarantined": bool(reply.get("quarantined")),
            }
        return result

    def approve_turn(self, turn_id):
        self._require_available()
        self._advance()
        key, record = self._active_record()
        found = self._marker_messages(
            record,
            lambda item: item.get("turn_id") == turn_id
            or item.get("generation_id") == turn_id)
        if not found:
            raise ToolError("turn_not_found")
        index, message, marker = found
        if index != len(record["messages"]) - 1:
            raise ToolError("turn_not_latest")
        if (message.get("extra") or {}).get("primusQuarantine"):
            raise ToolError("turn_quarantined")
        status = marker.get("turn_status")
        if status == "approved":
            return {
                "session": self._identity(key, record),
                "turn_id": marker.get("turn_id"),
                "generation_id": marker.get("generation_id"),
                "reply_index": index,
                "status": "approved",
                "already_approved": True,
                "history_count": len(record["messages"]),
            }
        if status != "pending_approval":
            raise ToolError("turn_not_ready")
        marker["turn_status"] = "approved"
        marker["approved_at"] = 1
        return {
            "session": self._identity(key, record),
            "turn_id": marker.get("turn_id"),
            "generation_id": marker.get("generation_id"),
            "reply_index": index,
            "status": "approved",
            "already_approved": False,
            "history_count": len(record["messages"]),
        }

    def cancel_generation(self):
        self._require_available()
        self._advance()
        active = self.state.get("active_generation")
        if active:
            attempt = self.state["attempts"].get(active)
            if attempt and attempt.get("status") == "generating":
                attempt["cancelled"] = True
                attempt["status"] = "cancelled"
            self.state["active_generation"] = None
            return {"cancelled": True, "status": "cancelled", "generation_id": active}
        key = self.state.get("active_session")
        record = self.state["sessions"].get(key) if key else None
        if record is not None:
            return {"cancelled": False, "status": "idle",
                    "session": self._identity(key, record)}
        return {"cancelled": False, "status": "idle"}

    def status(self):
        self._require_available()
        self._advance()
        key = self.state.get("active_session")
        record = self.state["sessions"].get(key) if key else None
        active = self.state.get("active_generation")
        attempt = self.state["attempts"].get(active) if active else None
        latest_marker = None
        if record is not None:
            for index, message in enumerate(record["messages"]):
                marker = (message.get("extra") or {}).get("primusGateway") or {}
                if isinstance(marker, dict) and marker.get("generation_id"):
                    latest_marker = (index, marker)
        generation = None
        if attempt:
            generation = {
                "generation_id": attempt.get("generation_id"),
                "turn_id": attempt.get("turn_id"),
                "status": attempt.get("status"),
            }
        elif latest_marker:
            index, marker = latest_marker
            generation = {
                "generation_id": marker.get("generation_id"),
                "turn_id": marker.get("turn_id"),
                "status": marker.get("turn_status"),
                "reply_index": index,
            }
        last_turn = None
        if latest_marker:
            index, marker = latest_marker
            last_turn = {
                "generation_id": marker.get("generation_id"),
                "turn_id": marker.get("turn_id"),
                "status": marker.get("turn_status"),
                "message_index": index,
            }
        return {
            "available": True,
            "session": self._identity(key, record) if record else None,
            "generating": bool(attempt and attempt.get("status") == "generating"),
            "generation": generation,
            "last_turn": last_turn,
        }

    def restart(self):
        """Simulate an ST/browser restart: chats and markers survive, UI state does not."""
        self.state["active_generation"] = None
        self.state["active_session"] = None
        self.state["attempts"] = {}
        self.available = True

    def close(self):
        self.closed = True
