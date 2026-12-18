"""Experimental live SillyTavern session module (headless Chromium/CDP).

This is deliberately separate from ``st_headless.py`` (the stateless Primus
content engine that never runs SillyTavern or calls a model).  This module
controls a real, already running SillyTavern frontend through Chrome DevTools
Protocol while SillyTavern's native chat remains the only history store.

The module never writes a separate campaign history.  Small gateway markers
(``extra.primusGateway``) are stored in ST's native messages to make retries
idempotent and approvals durable; campaign validation inside SillyTavern (for
example Primus Bridge) still runs through ST's native events and is never
bypassed.
"""
import base64
import hashlib
import json
import math
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
import uuid

from .core import ToolError
from .modules import Module, ModuleError

IDEMPOTENCY = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_OFFSET = 100000
MAX_HISTORY_LIMIT = 100
MAX_LIST_LIMIT = 100
MAX_HISTORY_TEXT = 4000
MAX_REPLY_CHARS = 4000
MAX_OFFSET_READ = 2_000_000
MAX_MESSAGE_CHARS = 20_000
GENERATION_STATES = frozenset((
    "generating", "pending_approval", "approved", "blocked", "failed",
    "cancelled", "idle",
))
LOOPBACK_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))


def _clean(value, limit):
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isprintable())[:limit]


def _session_view(value):
    if not isinstance(value, dict):
        return None
    character = _clean(value.get("character"), 200)
    chat = _clean(value.get("chat"), 200)
    if not character or not chat:
        return None
    return {"character": character, "chat": chat}


def _gateway_marker(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ("message_id", "generation_id", "turn_id", "turn_status"):
        item = value.get(key)
        if isinstance(item, str) and item:
            result[key] = _clean(item, 128)
    if type(value.get("approved_at")) in (int, float):
        result["approved_at"] = value["approved_at"]
    return result


def _message_view(value):
    if not isinstance(value, dict):
        return None
    text = value.get("text") if isinstance(value.get("text"), str) else ""
    page = text[:MAX_HISTORY_TEXT]
    role = value.get("role")
    if role not in ("user", "assistant", "system"):
        role = "assistant"
    index = value.get("index")
    if type(index) is not int or index < 0:
        index = 0
    return {
        "index": index,
        "role": role,
        "name": _clean(value.get("name"), 100),
        "text": page,
        "text_length": len(text),
        "truncated": len(text) > len(page),
        "gateway": _gateway_marker(value.get("gateway")),
        "quarantined": bool(value.get("quarantined")),
    }


def _generation_result(value, *, offset=0, limit=MAX_REPLY_CHARS):
    if not isinstance(value, dict):
        raise ToolError("st_failed")
    status = value.get("status")
    if status not in GENERATION_STATES:
        status = "failed"
    result = {
        "session": _session_view(value.get("session")),
        "generation_id": _clean(value.get("generation_id"), 128) or None,
        "turn_id": _clean(value.get("turn_id"), 128) or None,
        "status": status,
        "reply": None,
    }
    reply = value.get("reply")
    if isinstance(reply, dict):
        text = reply.get("text") if isinstance(reply.get("text"), str) else ""
        page = text[offset:offset + limit]
        next_offset = offset + len(page) if offset + len(page) < len(text) else None
        index = reply.get("index")
        if type(index) is not int or index < 0:
            index = None
        result["reply"] = {
            "index": index,
            "role": "assistant",
            "name": _clean(reply.get("name"), 100),
            "text": page,
            "text_length": len(text),
            "offset": offset,
            "next": next_offset,
            "truncated": next_offset is not None,
            "approved": status == "approved" or bool(reply.get("approved")),
            "pending_approval": status == "pending_approval"
                                or bool(reply.get("pending_approval")),
            "quarantined": bool(reply.get("quarantined"))
                             or status == "blocked",
        }
    return result


def _int_arg(args, key, default, minimum, maximum):
    value = args.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ToolError("invalid_arguments")
    return value


def _seconds(args, key, default, maximum):
    value = args.get(key, default)
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ToolError("invalid_arguments")
    if value < 0 or value > maximum:
        raise ToolError("invalid_arguments")
    return float(value)


def _idempotency_key(args, key="idempotency_key"):
    value = args.get(key)
    if value is None:
        return uuid.uuid4().hex
    if type(value) is not str or not IDEMPOTENCY.fullmatch(value):
        raise ToolError("invalid_arguments")
    return value


def _loopback_url(value, name):
    if not isinstance(value, str) or not 1 <= len(value) <= 512:
        raise ValueError("invalid " + name)
    parsed = urllib.parse.urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.hostname.lower() not in LOOPBACK_HOSTS
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ValueError(name + " must be a plain loopback URL")
    return value.rstrip("/")


def _schema(properties):
    return {"type": "object", "properties": properties,
            "additionalProperties": False}


class _WebSocket:
    """Minimal RFC 6455 client used only for loopback Chrome CDP."""

    GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, url, timeout):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
            raise OSError("unsupported WebSocket URL")
        if parsed.hostname.lower() not in LOOPBACK_HOSTS:
            raise OSError("CDP WebSocket must be loopback")
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        self.socket = socket.create_connection((parsed.hostname, port), timeout=timeout)
        if parsed.scheme == "wss":
            self.socket = ssl.create_default_context().wrap_socket(
                self.socket, server_hostname=parsed.hostname)
        self.socket.settimeout(timeout)
        self.buffer = bytearray()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        request = (
            "GET %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
            % (path, parsed.hostname, port, key)
        ).encode("ascii")
        self.socket.sendall(request)
        while b"\r\n\r\n" not in self.buffer:
            chunk = self.socket.recv(4096)
            if not chunk:
                raise OSError("WebSocket handshake closed")
            self.buffer.extend(chunk)
            if len(self.buffer) > 65536:
                raise OSError("WebSocket handshake too large")
        header_end = self.buffer.find(b"\r\n\r\n")
        headers = bytes(self.buffer[:header_end]).decode("latin-1").split("\r\n")
        del self.buffer[:header_end + 4]
        if not headers or "101" not in headers[0].split(" ")[1:2]:
            raise OSError("WebSocket handshake rejected")
        expected = base64.b64encode(
            hashlib.sha1((key + self.GUID).encode("ascii")).digest()).decode("ascii")
        found = False
        for line in headers[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                if name.strip().lower() == "sec-websocket-accept":
                    found = value.strip() == expected
        if not found:
            raise OSError("WebSocket accept mismatch")

    def _read_exact(self, count):
        while len(self.buffer) < count:
            chunk = self.socket.recv(max(4096, count - len(self.buffer)))
            if not chunk:
                raise OSError("WebSocket closed")
            self.buffer.extend(chunk)
        value = bytes(self.buffer[:count])
        del self.buffer[:count]
        return value

    def _send_frame(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length <= 0xFFFF:
            header.append(0x80 | 126)
            header.extend(length.to_bytes(2, "big"))
        else:
            header.append(0x80 | 127)
            header.extend(length.to_bytes(8, "big"))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.socket.sendall(bytes(header) + masked)

    def send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self):
        fragments = []
        while True:
            first, second = self._read_exact(2)
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = int.from_bytes(self._read_exact(2), "big")
            elif length == 127:
                length = int.from_bytes(self._read_exact(8), "big")
            if length > 16_000_000:
                raise OSError("WebSocket frame too large")
            mask = self._read_exact(4) if masked else None
            payload = self._read_exact(length)
            if mask is not None:
                payload = bytes(byte ^ mask[index % 4]
                                for index, byte in enumerate(payload))
            if opcode == 0x8:
                raise OSError("WebSocket closed by peer")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", "replace")
                continue
            raise OSError("unsupported WebSocket opcode")

    def close(self):
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.socket.close()
        except Exception:
            pass


class _CdpPage:
    def __init__(self, ws_url, timeout):
        self.websocket = _WebSocket(ws_url, timeout)
        self._next_id = 0

    def call(self, method, params=None):
        self._next_id += 1
        ident = self._next_id
        self.websocket.send_text(json.dumps({
            "id": ident, "method": method, "params": params or {},
        }, ensure_ascii=True))
        while True:
            message = json.loads(self.websocket.recv_text())
            if message.get("id") != ident:
                continue
            if "error" in message:
                raise OSError("CDP command failed")
            return message.get("result", {})

    def evaluate(self, expression):
        result = self.call("Runtime.evaluate", {
            "expression": expression,
            "awaitPromise": True,
            "returnByValue": True,
            "userGesture": False,
        })
        if "exceptionDetails" in result:
            raise OSError("CDP evaluation failed")
        remote = result.get("result", {})
        if remote.get("type") == "undefined":
            return None
        if "value" not in remote:
            return None
        return remote["value"]

    def close(self):
        self.websocket.close()


def _js_args(args):
    return json.dumps(args, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":"))


def _js_async(body, args):
    return "(async (args) => {" + body + "})(" + _js_args(args) + ")"


_JS_PROBE = """(() => {
  const c = window.SillyTavern && window.SillyTavern.getContext
    ? window.SillyTavern.getContext() : null;
  return {ready: document.readyState === 'complete' && !!c,
          hasSt: !!c, href: String(location.href)};
})()"""

_JS_CHARS_READY = """(() => {
  return (async () => {
    try {
      const c = window.SillyTavern && window.SillyTavern.getContext
        ? window.SillyTavern.getContext() : null;
      if (!c) return false;
      if (Array.isArray(c.characters) && c.characters.length > 0) return true;
      const res = await fetch('/api/characters/all', {
        method: 'POST', headers: c.getRequestHeaders(), body: '{}'
      });
      if (!res.ok) return false;
      const data = await res.json();
      return Array.isArray(data) && data.length === 0;
    } catch (e) { return false; }
  })();
})()"""

_JS_HEALTH = """(() => {
  try {
    const c = window.SillyTavern && window.SillyTavern.getContext
      ? window.SillyTavern.getContext() : null;
    if (!c) return {error: 'st_not_ready'};
    const chars = Array.isArray(c.characters) ? c.characters : [];
    const active = chars[c.characterId] || chars[Number(c.characterId)];
    const character = active && typeof active.name === 'string'
      ? active.name.slice(0, 200) : '';
    return {available: true, driver: 'cdp',
            session_open: !!c.chatId,
            session: c.chatId ? {character: character,
              chat: String(c.chatId).slice(0, 200)} : null};
  } catch (e) { return {error: 'st_failed'}; }
})()"""

_JS_SESSION = """(() => {
  const c = window.SillyTavern && window.SillyTavern.getContext
    ? window.SillyTavern.getContext() : null;
  if (!c) return null;
  if (!c.chatId) return null;
  const chars = Array.isArray(c.characters) ? c.characters : [];
  const active = chars[c.characterId] || chars[Number(c.characterId)];
  const character = active && typeof active.name === 'string'
    ? active.name.slice(0, 200) : String(c.name2 || '').slice(0, 200);
  return {character: character, chat: String(c.chatId).slice(0, 200)};
})()"""

_JS_LIST_PROFILES = """(() => {
  return (async () => {
    try {
      const c = window.SillyTavern && window.SillyTavern.getContext
        ? window.SillyTavern.getContext() : null;
      if (!c) return {error: 'st_not_ready'};
      const headers = c.getRequestHeaders();
      const profiles = [];
      try {
        const res = await fetch('/api/users/list', {
          method: 'POST', headers, body: '{}'
        });
        if (res.ok) {
          const data = await res.json();
          if (Array.isArray(data)) {
            for (const u of data) {
              if (u && typeof u.handle === 'string') {
                profiles.push({id: u.handle.slice(0, 100),
                  name: (typeof u.name === 'string' ? u.name : u.handle).slice(0, 100),
                  kind: 'user', active: false});
              }
            }
          }
        }
      } catch (e) {}
      if (!profiles.some(p => p.kind === 'user')) {
        profiles.push({id: 'default-user', name: 'default-user',
                       kind: 'user', active: true});
      } else if (profiles.length === 1) {
        profiles[0].active = true;
      }
      try {
        const list = c.ConnectionManagerRequestService
          && c.ConnectionManagerRequestService.getSupportedProfiles
          ? c.ConnectionManagerRequestService.getSupportedProfiles() : [];
        if (Array.isArray(list)) {
          for (const p of list) {
            if (p && typeof p.id === 'string') {
              const item = {id: p.id.slice(0, 100),
                name: (typeof p.name === 'string' ? p.name : p.id).slice(0, 100),
                kind: 'connection', active: false};
              if (typeof p.api === 'string') item.api = p.api.slice(0, 32);
              if (typeof p.model === 'string') item.model = p.model.slice(0, 100);
              profiles.push(item);
            }
          }
        }
      } catch (e) {}
      return {profiles};
    } catch (e) { return {error: 'st_failed'}; }
  })();
})()"""

_JS_LIST_SESSIONS = """(() => {
  return (async () => {
    try {
      const c = window.SillyTavern && window.SillyTavern.getContext
        ? window.SillyTavern.getContext() : null;
      if (!c) return {error: 'st_not_ready'};
      const headers = c.getRequestHeaders();
      const res = await fetch('/api/characters/all', {
        method: 'POST', headers, body: '{}'
      });
      if (!res.ok) return {error: 'st_failed'};
      const chars = await res.json();
      const charsList = Array.isArray(chars) ? chars : [];
      const activeChars = Array.isArray(c.characters) ? c.characters : [];
      const activeChar = activeChars[c.characterId] || activeChars[Number(c.characterId)];
      const activeAvatar = activeChar && typeof activeChar.avatar === 'string'
        ? activeChar.avatar : null;
      const sessions = [];
      for (const ch of charsList) {
        if (!ch || typeof ch.avatar !== 'string' || typeof ch.name !== 'string') continue;
        let chats = [];
        try {
          const r = await fetch('/api/characters/chats', {
            method: 'POST', headers,
            body: JSON.stringify({avatar_url: ch.avatar, simple: true})
          });
          if (r.ok) {
            const data = await r.json();
            if (Array.isArray(data)) chats = data;
          }
        } catch (e) {}
        for (const item of chats) {
          if (!item || typeof item !== 'object') continue;
          const file = typeof item.file_id === 'string' ? item.file_id
            : (typeof item.file_name === 'string'
              ? item.file_name.replace(/\\.jsonl$/, '') : null);
          if (!file) continue;
          sessions.push({
            character: ch.name.slice(0, 200), chat: file.slice(0, 200),
            active: ch.avatar === activeAvatar && file === c.chatId
          });
        }
      }
      return {sessions};
    } catch (e) { return {error: 'st_failed'}; }
  })();
})()"""

_JS_READ_HISTORY = """(() => {
  try {
    const c = window.SillyTavern && window.SillyTavern.getContext
      ? window.SillyTavern.getContext() : null;
    if (!c) return {error: 'st_not_ready'};
    if (!c.chatId) return {error: 'no_session'};
    const messages = (Array.isArray(c.chat) ? c.chat : []).map((m, i) => {
      const extra = m && typeof m.extra === 'object' && m.extra ? m.extra : {};
      const marker = extra.primusGateway && typeof extra.primusGateway === 'object'
        ? extra.primusGateway : {};
      const gateway = {};
      for (const key of ['message_id', 'generation_id', 'turn_id', 'turn_status']) {
        if (typeof marker[key] === 'string') gateway[key] = marker[key].slice(0, 128);
      }
      if (typeof marker.approved_at === 'number') gateway.approved_at = marker.approved_at;
      return {
        index: i,
        role: m && m.is_user ? 'user' : (m && m.is_system ? 'system' : 'assistant'),
        name: m && typeof m.name === 'string' ? m.name.slice(0, 100) : '',
        text: m && typeof m.mes === 'string' ? m.mes : '',
        gateway: gateway,
        quarantined: !!extra.primusQuarantine
      };
    });
    return {session: """ + _JS_SESSION + """, messages: messages, total: messages.length};
  } catch (e) { return {error: 'st_failed'}; }
})()"""

_JS_PREPARE_CONTEXT = """(() => {
  return (async () => {
    try {
      const c = window.SillyTavern && window.SillyTavern.getContext
        ? window.SillyTavern.getContext() : null;
      if (!c) return {error: 'st_not_ready'};
      if (!c.chatId) return {error: 'no_session'};
      let capturedChat = null, capturedPrompt = null;
      const events = c.eventTypes || {};
      const onData = (data, dryRun) => {
        if (!dryRun || !data || typeof data !== 'object') return;
        if (Array.isArray(data.prompt)) capturedChat = data.prompt;
        else if (typeof data.prompt === 'string') capturedPrompt = data.prompt;
      };
      const onChat = data => {
        if (data && data.dryRun && Array.isArray(data.chat)) capturedChat = data.chat;
      };
      const onCombined = data => {
        if (data && data.dryRun && typeof data.prompt === 'string') {
          capturedPrompt = data.prompt;
        }
      };
      const attached = [];
      const attach = (name, fn) => {
        if (events[name] && c.eventSource && c.eventSource.on) {
          c.eventSource.on(events[name], fn);
          attached.push([events[name], fn]);
        }
      };
      attach('GENERATE_AFTER_DATA', onData);
      attach('CHAT_COMPLETION_PROMPT_READY', onChat);
      attach('GENERATE_AFTER_COMBINE_PROMPTS', onCombined);
      try {
        await c.generate('normal', {}, true);
      } finally {
        for (const pair of attached) {
          try { c.eventSource.removeListener(pair[0], pair[1]); } catch (e) {}
        }
      }
      const result = {
        session: """ + _JS_SESSION + """,
        character: typeof c.name2 === 'string' ? c.name2.slice(0, 200) : '',
        user: typeof c.name1 === 'string' ? c.name1.slice(0, 200) : '',
        history_count: Array.isArray(c.chat) ? c.chat.length : 0
      };
      if (capturedChat) {
        result.format = 'chat_messages';
        result.messages = capturedChat.map(item => {
          if (typeof item === 'string') return {role: 'user', content: item};
          const content = item && typeof item.content === 'string'
            ? item.content
            : (item && item.content != null ? JSON.stringify(item.content) : '');
          return {role: item && typeof item.role === 'string' ? item.role : 'user',
                  content: content};
        });
      } else {
        result.format = 'text';
        result.prompt = capturedPrompt || '';
      }
      return result;
    } catch (e) { return {error: 'st_failed'}; }
  })();
})()"""

_JS_CANCEL = """(() => {
  return (async () => {
    try {
      const c = window.SillyTavern && window.SillyTavern.getContext
        ? window.SillyTavern.getContext() : null;
      if (!c) return {error: 'st_not_ready'};
      const state = window.__primusGatewayLive;
      let cancelled = false, genId = null;
      if (state && state.active && state.active.status === 'generating') {
        state.active.stop_requested = true;
        state.active.status = 'cancelled';
        genId = state.active.generation_id;
        cancelled = true;
        state.active = null;
      }
      try {
        const script = await import('/script.js');
        const generating = script.isGenerating && script.isGenerating();
        if (generating && script.stopGeneration) {
          const stopped = script.stopGeneration();
          cancelled = cancelled || stopped === true;
        }
      } catch (e) {}
      return {cancelled: cancelled, status: cancelled ? 'cancelled' : 'idle',
              generation_id: genId, session: """ + _JS_SESSION + """};
    } catch (e) { return {error: 'st_failed'}; }
  })();
})()"""

_JS_STATUS = """(() => {
  return (async () => {
    try {
      const c = window.SillyTavern && window.SillyTavern.getContext
        ? window.SillyTavern.getContext() : null;
      if (!c) return {error: 'st_not_ready'};
      let generating = false;
      try {
        const script = await import('/script.js');
        generating = !!(script.isGenerating && script.isGenerating());
      } catch (e) {}
      const state = window.__primusGatewayLive;
      const active = state && state.active ? state.active : null;
      const chat = Array.isArray(c.chat) ? c.chat : [];
      let latest = null;
      for (let i = chat.length - 1; i >= 0; i--) {
        const marker = chat[i] && chat[i].extra && chat[i].extra.primusGateway;
        if (marker && marker.generation_id) {
          latest = {index: i, marker: marker, message: chat[i]};
          break;
        }
      }
      return {
        available: true,
        session: """ + _JS_SESSION + """,
        generating: generating || !!(active && active.status === 'generating'),
        generation: active
          ? {generation_id: active.generation_id, turn_id: active.turn_id,
             status: active.status}
          : (latest ? {generation_id: latest.marker.generation_id,
                       turn_id: latest.marker.turn_id || null,
                       status: latest.marker.turn_status || 'pending_approval',
                       reply_index: latest.message.is_user ? null : latest.index}
                    : null),
        last_turn: latest ? {generation_id: latest.marker.generation_id,
                             turn_id: latest.marker.turn_id || null,
                             status: latest.marker.turn_status || 'pending_approval',
                             message_index: latest.index} : null
      };
    } catch (e) { return {error: 'st_failed'}; }
  })();
})()"""


def _raise_js_error(value):
    if not isinstance(value, dict):
        raise ToolError("st_failed")
    if value.get("error"):
        code = value.get("error")
        if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            code = "st_failed"
        raise ToolError(code)
    return value


class CdpSillyTavernDriver:
    """Drive the real SillyTavern page in a headless Chrome via CDP."""

    driver_name = "cdp"

    def __init__(self, st_url, cdp_url, *, timeout=10.0):
        self.st_url = _loopback_url(st_url, "st_url")
        self.cdp_url = _loopback_url(cdp_url, "cdp_url")
        self.timeout = max(0.2, min(60.0, float(timeout)))
        self._lock = threading.RLock()
        self._page = None

    def _local_open(self, url, *, method="GET", timeout=None, data=None):
        parsed = urllib.parse.urlsplit(url)
        if (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
            raise OSError("non-loopback local request")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(url, method=method, data=data)
        with opener.open(request, timeout=timeout or min(self.timeout, 5.0)) as response:
            if not 200 <= response.status < 300:
                raise OSError("local HTTP error")
            return response.read(4_000_000)

    def _cdp_json(self, path, *, method="GET"):
        raw = self._local_open(self.cdp_url.rstrip("/") + path, method=method,
                               timeout=min(self.timeout, 5.0))
        return json.loads(raw.decode("utf-8"))

    def _new_page(self):
        targets = self._cdp_json("/json/list")
        pages = [item for item in targets
                 if isinstance(item, dict) and item.get("type") == "page"
                 and isinstance(item.get("webSocketDebuggerUrl"), str)]
        chosen = next((item for item in pages
                       if str(item.get("url", "")).startswith(self.st_url)), None)
        if chosen is None and pages:
            chosen = pages[0]
        if chosen is None:
            try:
                created = self._cdp_json(
                    "/json/new?" + urllib.parse.quote(self.st_url, safe=":/"), method="PUT")
                if isinstance(created, dict) and isinstance(
                        created.get("webSocketDebuggerUrl"), str):
                    chosen = created
            except Exception:
                chosen = None
        if chosen is None:
            raise ToolError("st_unavailable")
        return _CdpPage(chosen["webSocketDebuggerUrl"], self.timeout)

    def _same_origin(self, href):
        try:
            a = urllib.parse.urlsplit(str(href))
            b = urllib.parse.urlsplit(self.st_url)
            return (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port)
        except Exception:
            return False

    def _page_ready(self):
        probe = self._page.evaluate(_JS_PROBE)
        if not (isinstance(probe, dict) and probe.get("ready")
                and self._same_origin(probe.get("href"))):
            return False, probe
        ready = self._page.evaluate(_JS_CHARS_READY)
        return ready is True, probe

    def _ensure_page_ready(self):
        ready, probe = self._page_ready()
        if ready:
            return
        if not (isinstance(probe, dict) and probe.get("hasSt")
                and self._same_origin(probe.get("href"))):
            self._page.call("Page.navigate", {"url": self.st_url + "/"})
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            time.sleep(0.15)
            try:
                ready, _probe = self._page_ready()
            except Exception:
                ready = False
            if ready:
                return
        raise ToolError("st_unavailable")

    def _reset_page(self):
        if self._page is not None:
            try:
                self._page.close()
            except Exception:
                pass
        self._page = None

    def _evaluate(self, expression, *, retry=True):
        attempts = 2 if retry else 1
        last_error = None
        for attempt in range(attempts):
            try:
                with self._lock:
                    if self._page is None:
                        self._page = self._new_page()
                    self._ensure_page_ready()
                    return self._page.evaluate(expression)
            except ToolError as exc:
                last_error = exc
                self._reset_page()
                if attempt + 1 >= attempts:
                    raise
            except Exception:
                last_error = ToolError("st_unavailable")
                self._reset_page()
                if attempt + 1 >= attempts:
                    raise ToolError("st_unavailable") from None
        raise last_error or ToolError("st_unavailable")

    def _check_http(self):
        try:
            self._local_open(self.st_url + "/csrf-token", timeout=min(self.timeout, 5.0))
            return True
        except Exception:
            return False

    def _call_js(self, expression, *, retry=True, args=None):
        value = self._evaluate(expression, retry=retry)
        return _raise_js_error(value)

    # -- driver methods --------------------------------------------------

    def health(self):
        if not self._check_http():
            return {"available": False, "reason": "st_unreachable", "driver": "cdp"}
        try:
            value = self._call_js(_JS_HEALTH, retry=True)
        except ToolError as exc:
            return {"available": False, "reason": exc.code, "driver": "cdp"}
        value["driver"] = "cdp"
        return value

    def list_profiles(self):
        if not self._check_http():
            raise ToolError("st_unavailable")
        value = self._call_js(_JS_LIST_PROFILES, retry=True)
        profiles = value.get("profiles")
        return profiles if isinstance(profiles, list) else []

    def list_sessions(self):
        if not self._check_http():
            raise ToolError("st_unavailable")
        value = self._call_js(_JS_LIST_SESSIONS, retry=True)
        sessions = value.get("sessions")
        return sessions if isinstance(sessions, list) else []

    def open_session(self, character, chat):
        if not self._check_http():
            raise ToolError("st_unavailable")
        expression = _js_async("""
          try {
            const c = window.SillyTavern && window.SillyTavern.getContext
              ? window.SillyTavern.getContext() : null;
            if (!c) return {error: 'st_not_ready'};
            const chars = Array.isArray(c.characters) ? c.characters : [];
            const ch = chars.find(item => item && item.name === args.character);
            if (!ch || typeof ch.avatar !== 'string') return {error: 'session_not_found'};
            const headers = c.getRequestHeaders();
            const res = await fetch('/api/characters/chats', {
              method: 'POST', headers,
              body: JSON.stringify({avatar_url: ch.avatar, simple: true})
            });
            if (!res.ok) return {error: 'st_failed'};
            const data = await res.json();
            const files = Array.isArray(data) ? data : [];
            const exists = files.some(item => {
              if (!item || typeof item !== 'object') return false;
              const file = typeof item.file_id === 'string' ? item.file_id
                : (typeof item.file_name === 'string'
                  ? item.file_name.replace(/\\.jsonl$/, '') : null);
              return file === args.chat;
            });
            if (!exists) return {error: 'session_not_found'};
            const id = chars.indexOf(ch);
            if (id < 0) return {error: 'session_not_found'};
            await c.selectCharacterById(id, {switchMenu: false});
            let fresh = window.SillyTavern.getContext();
            if (fresh.chatId !== args.chat) await fresh.openCharacterChat(args.chat);
            fresh = window.SillyTavern.getContext();
            return {session: {character: ch.name.slice(0, 200),
                              chat: String(fresh.chatId || args.chat).slice(0, 200)},
                    history_count: Array.isArray(fresh.chat) ? fresh.chat.length : 0};
          } catch (e) { return {error: 'st_failed'}; }
        """, {"character": character, "chat": chat})
        value = self._call_js(expression, retry=False)
        value["history_count"] = int(value.get("history_count", 0)) \
            if type(value.get("history_count")) is int else 0
        return value

    def read_history(self, offset, limit):
        value = self._call_js(_JS_READ_HISTORY, retry=True)
        messages = value.get("messages")
        messages = messages if isinstance(messages, list) else []
        total = len(messages)
        return {
            "session": value.get("session"),
            "messages": messages[offset:offset + limit],
            "total": total,
            "offset": offset,
        }

    def prepare_context(self):
        return self._call_js(_JS_PREPARE_CONTEXT, retry=True)

    def send_message(self, text, message_id):
        expression = _js_async("""
          try {
            const c = window.SillyTavern && window.SillyTavern.getContext
              ? window.SillyTavern.getContext() : null;
            if (!c) return {error: 'st_not_ready'};
            if (!c.chatId) return {error: 'no_session'};
            const script = await import('/script.js');
            if (script.isGenerating && script.isGenerating()) {
              return {error: 'generation_in_progress'};
            }
            const find = () => {
              const cur = window.SillyTavern.getContext();
              return cur.chat.findIndex(m => m && m.extra && m.extra.primusGateway
                && m.extra.primusGateway.message_id === args.message_id);
            };
            let index = find();
            if (index >= 0) {
              const cur = window.SillyTavern.getContext();
              return {session: """ + _JS_SESSION + """,
                      message: {index: index}, history_count: cur.chat.length,
                      already_present: true};
            }
            const cur = window.SillyTavern.getContext();
            const last = cur.chat[cur.chat.length - 1];
            const lastMarker = last && last.extra && last.extra.primusGateway;
            if (last && !last.is_user && lastMarker
                && lastMarker.turn_status === 'pending_approval') {
              return {error: 'turn_not_approved'};
            }
            await script.sendMessageAsUser(args.text);
            const after = window.SillyTavern.getContext();
            index = after.chat.length - 1;
            const msg = after.chat[index];
            if (!msg || !msg.is_user) return {error: 'st_failed'};
            msg.extra = msg.extra || {};
            msg.extra.primusGateway = Object.assign({}, msg.extra.primusGateway || {}, {
              message_id: args.message_id, turn_status: 'message_sent'
            });
            await after.saveChat();
            return {session: """ + _JS_SESSION + """,
                    message: {index: index}, history_count: after.chat.length,
                    already_present: false};
          } catch (e) { return {error: 'st_failed'}; }
        """, {"text": text, "message_id": message_id})
        value = self._call_js(expression, retry=False)
        index = value.get("message", {}).get("index", 0) \
            if isinstance(value.get("message"), dict) else 0
        if type(index) is not int or index < 0:
            index = 0
        history = self.read_history(index, 1)
        message = next((item for item in history["messages"]
                        if item.get("index") == index), None)
        value["message"] = message or {"index": index}
        return value

    def generate(self, generation_id, timeout):
        if not self._check_http():
            raise ToolError("st_unavailable")
        value = self._call_js(_js_async("""
          try {
            const getCtx = () => window.SillyTavern && window.SillyTavern.getContext
              ? window.SillyTavern.getContext() : null;
            const c = getCtx();
            if (!c) return {error: 'st_not_ready'};
            if (!c.chatId) return {error: 'no_session'};
            const script = await import('/script.js');
            const state = window.__primusGatewayLive
              || (window.__primusGatewayLive = {attempts: {}, active: null});
            const genId = args.generation_id;
            const chat = Array.isArray(c.chat) ? c.chat : [];
            let marker = null;
            for (let i = chat.length - 1; i >= 0; i--) {
              const gw = chat[i] && chat[i].extra && chat[i].extra.primusGateway;
              if (gw && gw.generation_id === genId) {
                marker = {index: i, message: chat[i], marker: gw};
                break;
              }
            }
            if (marker) {
              return {status: marker.marker.turn_status || 'pending_approval',
                      generation_id: genId, turn_id: marker.marker.turn_id || null,
                      reply_index: marker.message.is_user ? null : marker.index};
            }
            const attempt = state.attempts[genId];
            if (attempt && attempt.status !== 'generating') {
              return {status: attempt.status, generation_id: genId,
                      turn_id: attempt.turn_id, reply_index: attempt.reply_index};
            }
            if (attempt && attempt.status === 'generating') {
              return {status: 'generating', generation_id: genId,
                      turn_id: attempt.turn_id, reply_index: null};
            }
            if ((script.isGenerating && script.isGenerating())
                || (state.active && state.active.status === 'generating')) {
              return {error: 'generation_in_progress'};
            }
            if (c.onlineStatus === 'no_connection') {
              const button = document.getElementById('api_button_openai');
              if (button) button.click();
              for (let i = 0; i < 80; i++) {
                const cur = getCtx();
                if (cur && cur.onlineStatus !== 'no_connection') break;
                await new Promise(resolve => setTimeout(resolve, 100));
              }
              const cur = getCtx();
              if (!cur || cur.onlineStatus === 'no_connection') {
                return {error: 'model_unavailable'};
              }
            }
            const last = chat[chat.length - 1];
            if (!last || !last.is_user) return {error: 'message_required'};
            const turnId = 'turn:' + genId;
            const record = {generation_id: genId, turn_id: turnId,
                            status: 'generating', started_at: Date.now(),
                            reply_index: null, stop_requested: false};
            state.attempts[genId] = record;
            state.active = record;
            Promise.resolve().then(() => c.generate('normal')).then(async () => {
              const fresh = getCtx();
              if (!fresh) { record.status = 'failed'; state.active = null; return; }
              const messages = Array.isArray(fresh.chat) ? fresh.chat : [];
              const lastMsg = messages[messages.length - 1];
              const reply = lastMsg && !lastMsg.is_user
                && typeof lastMsg.mes === 'string' && lastMsg.mes.length > 0
                ? lastMsg : null;
              if (reply && !record.stop_requested) {
                reply.extra = reply.extra || {};
                const gw = reply.extra.primusGateway = Object.assign(
                  {}, reply.extra.primusGateway || {});
                gw.generation_id = genId;
                gw.turn_id = turnId;
                if (reply.extra.primusQuarantine) {
                  gw.turn_status = 'blocked'; record.status = 'blocked';
                } else {
                  gw.turn_status = 'pending_approval';
                  record.status = 'pending_approval';
                  record.reply_index = messages.length - 1;
                }
                try { await fresh.saveChat(); }
                catch (e) { record.status = 'failed'; }
              } else if (record.stop_requested || record.status === 'cancelled') {
                record.status = 'cancelled';
              } else {
                record.status = 'blocked';
              }
              if (state.active === record) state.active = null;
            }).catch(() => {
              if (record.status === 'generating') record.status = 'failed';
              if (state.active === record) state.active = null;
            });
            const keys = Object.keys(state.attempts);
            if (keys.length > 256) {
              for (const key of keys.slice(0, keys.length - 256)) {
                delete state.attempts[key];
              }
            }
            return {status: 'generating', generation_id: genId,
                    turn_id: turnId, reply_index: null};
          } catch (e) { return {error: 'st_failed'}; }
        """, {"generation_id": generation_id}), retry=False)
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            status = value.get("status")
            if status != "generating" or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
            try:
                value = self._call_js(_js_async("""
                  try {
                    const c = window.SillyTavern && window.SillyTavern.getContext
                      ? window.SillyTavern.getContext() : null;
                    if (!c) return {error: 'st_not_ready'};
                    const state = window.__primusGatewayLive;
                    const genId = args.generation_id;
                    const chat = Array.isArray(c.chat) ? c.chat : [];
                    let marker = null;
                    for (let i = chat.length - 1; i >= 0; i--) {
                      const gw = chat[i] && chat[i].extra && chat[i].extra.primusGateway;
                      if (gw && gw.generation_id === genId) {
                        marker = {index: i, message: chat[i], marker: gw}; break;
                      }
                    }
                    if (marker) {
                      return {status: marker.marker.turn_status || 'pending_approval',
                              generation_id: genId,
                              turn_id: marker.marker.turn_id || null,
                              reply_index: marker.message.is_user ? null : marker.index};
                    }
                    const attempt = state && state.attempts ? state.attempts[genId] : null;
                    if (!attempt) return {status: 'generating', generation_id: genId,
                                          turn_id: 'turn:' + genId, reply_index: null};
                    return {status: attempt.status, generation_id: genId,
                            turn_id: attempt.turn_id, reply_index: attempt.reply_index};
                  } catch (e) { return {error: 'st_failed'}; }
                """, {"generation_id": generation_id}), retry=True)
            except ToolError:
                raise
        raw_status = value.get("status")
        if raw_status == "generating":
            return _generation_result({
                "session": self._session_snapshot(),
                "generation_id": generation_id,
                "turn_id": "turn:" + generation_id,
                "status": "generating",
                "reply": None,
            })
        return self.read_response(generation_id, 0)

    def _session_snapshot(self):
        try:
            value = self._evaluate(_JS_SESSION, retry=True)
        except ToolError:
            return None
        return value if isinstance(value, dict) else None

    def read_response(self, generation_id, timeout):
        deadline = time.monotonic() + max(0.0, float(timeout))
        expression = _js_async("""
          try {
            const c = window.SillyTavern && window.SillyTavern.getContext
              ? window.SillyTavern.getContext() : null;
            if (!c) return {error: 'st_not_ready'};
            if (!c.chatId) return {error: 'no_session'};
            const state = window.__primusGatewayLive;
            const chat = Array.isArray(c.chat) ? c.chat : [];
            let genId = args.generation_id || null;
            if (!genId) {
              if (state && state.active && state.active.generation_id) {
                genId = state.active.generation_id;
              } else {
                for (let i = chat.length - 1; i >= 0; i--) {
                  const gw = chat[i] && chat[i].extra && chat[i].extra.primusGateway;
                  if (gw && gw.generation_id) { genId = gw.generation_id; break; }
                }
              }
            }
            if (!genId) return {error: 'no_response'};
            let marker = null;
            for (let i = chat.length - 1; i >= 0; i--) {
              const gw = chat[i] && chat[i].extra && chat[i].extra.primusGateway;
              if (gw && gw.generation_id === genId) {
                marker = {index: i, message: chat[i], marker: gw}; break;
              }
            }
            const attempt = state && state.attempts ? state.attempts[genId] : null;
            if (!marker && !attempt) return {error: 'generation_not_found'};
            let status, turnId, replyIndex, text = null, name = '';
            if (marker) {
              status = marker.marker.turn_status
                || (marker.message.is_user ? 'blocked' : 'pending_approval');
              turnId = marker.marker.turn_id || null;
              replyIndex = marker.message.is_user ? null : marker.index;
              if (!marker.message.is_user && typeof marker.message.mes === 'string') {
                text = marker.message.mes;
                name = typeof marker.message.name === 'string'
                  ? marker.message.name.slice(0, 100) : '';
              }
            } else {
              status = attempt.status; turnId = attempt.turn_id || null;
              replyIndex = attempt.reply_index == null ? null : attempt.reply_index;
            }
            return {session: """ + _JS_SESSION + """,
                    generation_id: genId, turn_id: turnId, status: status,
                    reply_index: replyIndex, reply_text: text, reply_name: name,
                    quarantined: !!(marker && marker.message.extra
                      && marker.message.extra.primusQuarantine)};
          } catch (e) { return {error: 'st_failed'}; }
        """, {"generation_id": generation_id})
        value = self._call_js(expression, retry=True)
        while value.get("status") == "generating" and time.monotonic() < deadline:
            time.sleep(0.1)
            value = self._call_js(expression, retry=True)
        status = value.get("status")
        if status not in GENERATION_STATES:
            status = "failed"
        reply = None
        if isinstance(value.get("reply_text"), str):
            reply = {
                "index": value.get("reply_index"),
                "role": "assistant",
                "name": value.get("reply_name", ""),
                "text": value["reply_text"],
                "approved": status == "approved",
                "pending_approval": status == "pending_approval",
                "quarantined": bool(value.get("quarantined")),
            }
        return {
            "session": value.get("session"),
            "generation_id": value.get("generation_id") or generation_id,
            "turn_id": value.get("turn_id"),
            "status": status,
            "reply": reply,
        }

    def approve_turn(self, turn_id):
        if not self._check_http():
            raise ToolError("st_unavailable")
        expression = _js_async("""
          try {
            const c = window.SillyTavern && window.SillyTavern.getContext
              ? window.SillyTavern.getContext() : null;
            if (!c) return {error: 'st_not_ready'};
            if (!c.chatId) return {error: 'no_session'};
            const chat = Array.isArray(c.chat) ? c.chat : [];
            let index = -1, msg = null, gw = null;
            for (let i = chat.length - 1; i >= 0; i--) {
              const marker = chat[i] && chat[i].extra && chat[i].extra.primusGateway;
              if (marker && (marker.turn_id === args.turn_id
                  || marker.generation_id === args.turn_id)) {
                index = i; msg = chat[i]; gw = marker; break;
              }
            }
            if (index < 0) return {error: 'turn_not_found'};
            if (index !== chat.length - 1) return {error: 'turn_not_latest'};
            if (msg.extra && msg.extra.primusQuarantine) {
              return {error: 'turn_quarantined'};
            }
            if (msg.is_user) return {error: 'turn_not_ready'};
            if (gw.turn_status === 'approved') {
              return {session: """ + _JS_SESSION + """,
                      turn_id: gw.turn_id || args.turn_id,
                      generation_id: gw.generation_id || null,
                      reply_index: index, status: 'approved',
                      already_approved: true, history_count: chat.length};
            }
            if (gw.turn_status !== 'pending_approval') {
              return {error: 'turn_not_ready'};
            }
            msg.extra.primusGateway = Object.assign({}, gw, {
              turn_status: 'approved', approved_at: Date.now()
            });
            await c.saveChat();
            return {session: """ + _JS_SESSION + """,
                    turn_id: msg.extra.primusGateway.turn_id || args.turn_id,
                    generation_id: msg.extra.primusGateway.generation_id || null,
                    reply_index: index, status: 'approved',
                    already_approved: false, history_count: chat.length};
          } catch (e) { return {error: 'st_failed'}; }
        """, {"turn_id": turn_id})
        return self._call_js(expression, retry=False)

    def cancel_generation(self):
        if not self._check_http():
            raise ToolError("st_unavailable")
        return self._call_js(_JS_CANCEL, retry=False)

    def status(self):
        if not self._check_http():
            raise ToolError("st_unavailable")
        value = self._call_js(_JS_STATUS, retry=True)
        value.setdefault("available", True)
        return value

    def close(self):
        with self._lock:
            self._reset_page()


class SillyTavernLiveModule(Module):
    name = "sillytavern_live"
    version = "0.1"
    description = ("Experimental control of a live SillyTavern session through "
                   "headless Chromium/CDP; ST remains the history source of truth.")
    requires = ()
    permissions = ("sillytavern.control",)
    config_schema = {
        "type": "object",
        "properties": {
            "backend": {"type": "string", "enum": ["cdp", "simulator"]},
            "st_url": {"type": "string", "minLength": 1, "maxLength": 512},
            "cdp_url": {"type": "string", "minLength": 1, "maxLength": 512},
            "allow_generation": {"type": "boolean"},
            "timeout": {"type": "number", "minimum": 0.2, "maximum": 60},
            "generation_timeout": {"type": "number", "minimum": 0, "maximum": 300},
        },
        "additionalProperties": False,
    }

    def __init__(self, driver=None):
        super().__init__()
        self._injected_driver = driver
        self.driver = None
        self.allow_generation = False
        self.timeout = 10.0
        self.generation_timeout = 30.0

    def configure(self, config):
        super().configure(config)
        self.allow_generation = config.get("allow_generation", False) is True
        self.permissions = (("sillytavern.control", "sillytavern.generate")
                            if self.allow_generation
                            else ("sillytavern.control",))
        try:
            self.timeout = float(config.get("timeout", 10.0))
            self.generation_timeout = float(config.get("generation_timeout", 30.0))
        except (TypeError, ValueError):
            raise ValueError("invalid SillyTavern live timeouts") from None
        if not 0.2 <= self.timeout <= 60 or not 0 <= self.generation_timeout <= 300:
            raise ValueError("invalid SillyTavern live timeouts")
        if self._injected_driver is not None:
            self.driver = self._injected_driver
            return
        backend = config.get("backend", "cdp")
        if backend == "simulator":
            from .st_simulator import SimulatedSillyTavern
            self.driver = SimulatedSillyTavern()
            return
        if backend != "cdp":
            raise ValueError("invalid SillyTavern live backend")
        try:
            st_url = _loopback_url(config.get("st_url"), "st_url")
            cdp_url = _loopback_url(config.get("cdp_url"), "cdp_url")
            self.driver = CdpSillyTavernDriver(
                st_url, cdp_url, timeout=self.timeout)
        except (TypeError, ValueError):
            raise ValueError("invalid SillyTavern live configuration") from None

    def _driver(self):
        if self.driver is None:
            raise ToolError("not_configured")
        return self.driver

    def _call(self, method, *args):
        driver = self._driver()
        try:
            return getattr(driver, method)(*args)
        except ToolError:
            raise
        except Exception:
            raise ToolError("st_failed") from None

    @staticmethod
    def _keys(args, allowed):
        if set(args) - set(allowed):
            raise ToolError("invalid_arguments")

    def _paged_list(self, rows, offset, limit):
        rows = rows if isinstance(rows, list) else []
        total = len(rows)
        page = rows[offset:offset + limit]
        return total, page, (offset + len(page) if offset + len(page) < total else None)

    def health(self, args):
        self._keys(args, ())
        try:
            value = self._call("health")
        except ToolError as exc:
            return {"available": False, "reason": exc.code, "driver": "unknown"}
        available = bool(value.get("available"))
        result = {"available": available, "driver": _clean(value.get("driver"), 32)}
        if not available and isinstance(value.get("reason"), str):
            result["reason"] = _clean(value["reason"], 64)
        if available:
            result["session_open"] = bool(value.get("session_open"))
        return result

    def profiles_list(self, args):
        self._keys(args, ("offset", "limit"))
        offset = _int_arg(args, "offset", 0, 0, MAX_OFFSET)
        limit = _int_arg(args, "limit", 50, 1, MAX_LIST_LIMIT)
        rows = self._call("list_profiles")
        profiles = []
        if isinstance(rows, list):
            for row in rows[:MAX_LIST_LIMIT * 4]:
                if not isinstance(row, dict):
                    continue
                ident = _clean(row.get("id"), 100)
                name = _clean(row.get("name"), 100) or ident
                kind = _clean(row.get("kind"), 32) or "user"
                if not ident:
                    continue
                item = {"id": ident, "name": name, "kind": kind,
                        "active": bool(row.get("active"))}
                if isinstance(row.get("api"), str):
                    item["api"] = _clean(row["api"], 32)
                if isinstance(row.get("model"), str):
                    item["model"] = _clean(row["model"], 100)
                profiles.append(item)
        total, page, next_offset = self._paged_list(profiles, offset, limit)
        return {"profiles": page, "total": total, "offset": offset,
                "next": next_offset}

    def sessions_list(self, args):
        self._keys(args, ("offset", "limit"))
        offset = _int_arg(args, "offset", 0, 0, MAX_OFFSET)
        limit = _int_arg(args, "limit", 50, 1, MAX_LIST_LIMIT)
        rows = self._call("list_sessions")
        sessions = []
        if isinstance(rows, list):
            for row in rows[:MAX_LIST_LIMIT * 4]:
                if not isinstance(row, dict):
                    continue
                session = _session_view(row)
                if session is None:
                    continue
                item = {"character": session["character"],
                        "chat": session["chat"],
                        "active": bool(row.get("active"))}
                if type(row.get("messages")) is int and row["messages"] >= 0:
                    item["messages"] = row["messages"]
                sessions.append(item)
        sessions.sort(key=lambda item: (item["character"], item["chat"]))
        total, page, next_offset = self._paged_list(sessions, offset, limit)
        return {"sessions": page, "total": total, "offset": offset,
                "next": next_offset}

    def session_open(self, args):
        self._keys(args, ("character", "chat"))
        character = args.get("character")
        chat = args.get("chat")
        if (not isinstance(character, str) or not isinstance(chat, str)
                or not 1 <= len(character) <= 200 or not 1 <= len(chat) <= 200
                or any(ord(c) < 32 for c in character + chat)):
            raise ToolError("invalid_arguments")
        value = self._call("open_session", character, chat)
        session = _session_view(value.get("session"))
        if session is None:
            raise ToolError("st_failed")
        count = value.get("history_count")
        return {"session": session,
                "history_count": count if type(count) is int and count >= 0 else 0}

    def history_read(self, args):
        self._keys(args, ("offset", "limit"))
        offset = _int_arg(args, "offset", 0, 0, MAX_OFFSET)
        limit = _int_arg(args, "limit", 50, 1, MAX_HISTORY_LIMIT)
        value = self._call("read_history", offset, limit)
        session = _session_view(value.get("session"))
        if session is None:
            raise ToolError("no_session")
        messages = []
        for row in value.get("messages", []) if isinstance(value.get("messages"), list) else []:
            view = _message_view(row)
            if view is not None:
                messages.append(view)
        total = value.get("total")
        if type(total) is not int or total < 0:
            total = len(messages)
        next_offset = offset + len(messages) if offset + len(messages) < total else None
        return {"session": session, "messages": messages, "total": total,
                "offset": offset, "next": next_offset}

    def context_prepare(self, args):
        self._keys(args, ())
        value = self._call("prepare_context")
        session = _session_view(value.get("session"))
        if session is None:
            raise ToolError("no_session")
        result = {
            "kind": "external_model_context",
            "model_called": False,
            "session": session,
            "character": _clean(value.get("character"), 200),
            "user": _clean(value.get("user"), 200),
            "history_count": value.get("history_count")
            if type(value.get("history_count")) is int else 0,
        }
        if value.get("format") == "chat_messages" and isinstance(value.get("messages"), list):
            messages = []
            for item in value["messages"]:
                if not isinstance(item, dict):
                    continue
                role = item.get("role")
                if role not in ("system", "user", "assistant", "tool"):
                    role = "user"
                content = item.get("content")
                if not isinstance(content, str):
                    content = "" if content is None else json.dumps(content, ensure_ascii=True)
                messages.append({"role": role, "content": content})
            result["format"] = "chat_messages"
            result["messages"] = messages
        else:
            prompt = value.get("prompt")
            result["format"] = "text"
            result["prompt"] = prompt if isinstance(prompt, str) else ""
        return result

    def message_send(self, args):
        self._keys(args, ("text", "idempotency_key"))
        text = args.get("text")
        if (not isinstance(text, str) or not 1 <= len(text) <= MAX_MESSAGE_CHARS
                or not text.strip()):
            raise ToolError("invalid_arguments")
        key = _idempotency_key(args)
        value = self._call("send_message", text, key)
        session = _session_view(value.get("session"))
        message = _message_view(value.get("message"))
        if session is None or message is None:
            raise ToolError("st_failed")
        count = value.get("history_count")
        return {
            "session": session,
            "message": message,
            "history_count": count if type(count) is int and count >= 0 else 0,
            "already_present": bool(value.get("already_present")),
            "idempotency_key": key,
        }

    def generate(self, args):
        self._keys(args, ("idempotency_key", "timeout"))
        if not self.allow_generation:
            raise ToolError("generation_disabled")
        key = _idempotency_key(args)
        timeout = _seconds(args, "timeout", self.generation_timeout, 300)
        value = self._call("generate", key, timeout)
        result = _generation_result(value, offset=0, limit=MAX_REPLY_CHARS)
        result["idempotency_key"] = key
        result["timeout"] = timeout
        return result

    def response_read(self, args):
        self._keys(args, ("generation_id", "offset", "limit", "timeout"))
        generation_id = args.get("generation_id")
        if generation_id is not None:
            if (not isinstance(generation_id, str)
                    or not 1 <= len(generation_id) <= 128
                    or any(ord(c) < 32 for c in generation_id)):
                raise ToolError("invalid_arguments")
        offset = _int_arg(args, "offset", 0, 0, MAX_OFFSET_READ)
        limit = _int_arg(args, "limit", MAX_REPLY_CHARS, 1, MAX_REPLY_CHARS)
        timeout = _seconds(args, "timeout", 0, 300)
        value = self._call("read_response", generation_id, timeout)
        return _generation_result(value, offset=offset, limit=limit)

    def turn_approve(self, args):
        self._keys(args, ("turn_id",))
        turn_id = args.get("turn_id")
        if (not isinstance(turn_id, str) or not 1 <= len(turn_id) <= 128
                or any(ord(c) < 32 for c in turn_id)):
            raise ToolError("invalid_arguments")
        value = self._call("approve_turn", turn_id)
        session = _session_view(value.get("session"))
        if session is None:
            raise ToolError("st_failed")
        reply_index = value.get("reply_index")
        return {
            "session": session,
            "turn_id": _clean(value.get("turn_id"), 128) or turn_id,
            "generation_id": _clean(value.get("generation_id"), 128) or None,
            "reply_index": reply_index if type(reply_index) is int else None,
            "status": "approved",
            "already_approved": bool(value.get("already_approved")),
            "history_count": value.get("history_count")
            if type(value.get("history_count")) is int else None,
        }

    def generate_cancel(self, args):
        self._keys(args, ())
        value = self._call("cancel_generation")
        result = {
            "cancelled": bool(value.get("cancelled")),
            "status": "cancelled" if value.get("cancelled") else "idle",
        }
        if isinstance(value.get("generation_id"), str):
            result["generation_id"] = _clean(value["generation_id"], 128)
        session = _session_view(value.get("session"))
        if session is not None:
            result["session"] = session
        return result

    def status(self, args):
        self._keys(args, ())
        try:
            value = self._call("status")
        except ToolError as exc:
            if exc.code in ("st_unavailable", "st_not_ready"):
                return {
                    "available": False, "reason": exc.code, "session": None,
                    "generating": False, "generation": None, "last_turn": None,
                    "model": {"generation_enabled": self.allow_generation},
                }
            raise
        result = {
            "available": bool(value.get("available", True)),
            "session": _session_view(value.get("session")),
            "generating": bool(value.get("generating")),
            "generation": None,
            "last_turn": None,
            "model": {"generation_enabled": self.allow_generation},
        }
        for key in ("generation", "last_turn"):
            item = value.get(key)
            if not isinstance(item, dict):
                continue
            row = {}
            for field in ("generation_id", "turn_id", "status"):
                if isinstance(item.get(field), str):
                    row[field] = _clean(item[field], 128)
            for field in ("reply_index", "message_index"):
                if type(item.get(field)) is int and item[field] >= 0:
                    row[field] = item[field]
            result[key] = row or None
        return result

    def register(self, registry):
        if self.driver is None:
            raise ModuleError("not_configured")
        def add(name, handler, description, properties, read_only=True):
            registry.add(name, handler, description, _schema(properties),
                         enabled=True, read_only=read_only,
                         writes_local=not read_only)
        add("st.live.health", self.health,
            "Check availability of the configured live SillyTavern page.", {}, read_only=True)
        add("st.live.profiles.list", self.profiles_list,
            "List user and connection profiles without credentials.",
            {"offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_LIMIT}},
            read_only=True)
        add("st.live.sessions.list", self.sessions_list,
            "List existing SillyTavern character/chat sessions.",
            {"offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_LIMIT}},
            read_only=True)
        add("st.live.session.open", self.session_open,
            "Open an existing SillyTavern session by character and chat id.",
            {"character": {"type": "string", "minLength": 1, "maxLength": 200},
             "chat": {"type": "string", "minLength": 1, "maxLength": 200}},
            read_only=False)
        add("st.live.history.read", self.history_read,
            "Read the active SillyTavern chat history with pagination.",
            {"offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": MAX_HISTORY_LIMIT}},
            read_only=True)
        add("st.live.context.prepare", self.context_prepare,
            "Prepare ST prompt context for an external model without calling any model.",
            {}, read_only=True)
        add("st.live.message.send", self.message_send,
            "Send a user message into the active ST chat; idempotency_key prevents duplicates.",
            {"text": {"type": "string", "minLength": 1, "maxLength": MAX_MESSAGE_CHARS},
             "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 64}},
            read_only=False)
        add("st.live.generate", self.generate,
            "Generate with the model configured in SillyTavern (requires allow_generation).",
            {"idempotency_key": {"type": "string", "minLength": 1, "maxLength": 64},
             "timeout": {"type": "number", "minimum": 0, "maximum": 300}},
            read_only=False)
        add("st.live.response.read", self.response_read,
            "Read a generated response with pagination and optional bounded wait.",
            {"generation_id": {"type": "string", "minLength": 1, "maxLength": 128},
             "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": MAX_REPLY_CHARS},
             "timeout": {"type": "number", "minimum": 0, "maximum": 300}},
            read_only=True)
        add("st.live.turn.approve", self.turn_approve,
            "Approve a completed generated turn (idempotent; rejects quarantined turns).",
            {"turn_id": {"type": "string", "minLength": 1, "maxLength": 128}},
            read_only=False)
        add("st.live.generate.cancel", self.generate_cancel,
            "Cancel an in-flight SillyTavern generation.", {}, read_only=False)
        add("st.live.status", self.status,
            "Report ST availability, active session and generation/approval status.",
            {}, read_only=True)

    def close(self):
        driver = self.driver
        if driver is not None:
            try:
                driver.close()
            except Exception:
                pass
