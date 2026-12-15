"""Headless SillyTavern-compatible content engine (read-only, stdlib only).

SillyTavern's value for roleplay is its *content model*: character cards
(V2 spec, optionally with an embedded ``character_book``), World Info /
lorebooks, personas and chat history.  This module reads those files from an
operator-chosen library directory and performs the deterministic parts of
SillyTavern's prompt pipeline - World Info activation and prompt assembly -
without the SillyTavern server, browser UI or any model call.  The language
model is whatever client is connected (ChatGPT through MCP/Actions, Gemini,
a CLI): it receives the assembled context from ``st.assemble`` and writes the
next reply itself.

The engine is stateless.  The caller keeps the chat history and passes it in,
so nothing here can modify a campaign; every tool is read-only and therefore
fits the gateway's trust model.  Dice are the only non-deterministic tool and
are journaled by the gateway, so replaying a request ID replays the roll.

Library layout (all optional)::

    <library>/cards/<name>.json      character card V2 (bare or {"spec","data"})
    <library>/lorebooks/<name>.json  standalone SillyTavern World Info export
    <library>/personas/<name>.json   {"name": ..., "description": ...}

Compatibility is deliberately partial and documented in ST_HEADLESS.md:
keyword/regex activation, selective logic, constant entries, recursion,
before/after/at-depth placement and a character budget are implemented;
timed effects (sticky/cooldown/delay), inclusion groups, vector matching and
scripts are not.
"""
import json
import random
import re
from pathlib import Path

from .core import ToolError

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,99}")
MAX_FILE = 4_000_000
MAX_HISTORY = 400
MAX_ENTRIES = 5000
KINDS = {"cards": "card", "lorebooks": "lorebook", "personas": "persona"}
# SillyTavern selectiveLogic values.
AND_ANY, NOT_ALL, NOT_ANY, AND_ALL = 0, 1, 2, 3
LOGIC = {"AND_ANY": AND_ANY, "NOT_ALL": NOT_ALL, "NOT_ANY": NOT_ANY, "AND_ALL": AND_ALL}
POSITION = {"before_char": "before", "after_char": "after", 0: "before", 1: "after",
            2: "before", 3: "after", 4: "depth"}


class Library:
    """Read-only access to one operator-selected asset directory."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError("SillyTavern library directory does not exist")

    def names(self, kind):
        folder = self.root / kind
        if not folder.is_dir():
            return []
        return sorted(p.stem for p in folder.glob("*.json")
                      if p.is_file() and not p.is_symlink() and NAME.fullmatch(p.stem))

    def load(self, kind, name):
        if kind not in KINDS or not isinstance(name, str) or not NAME.fullmatch(name):
            raise ToolError("invalid_arguments")
        path = self.root / kind / (name + ".json")
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE:
                raise ToolError("not_found")
            return json.loads(path.read_text(encoding="utf-8"))
        except ToolError:
            raise
        except (OSError, ValueError):
            raise ToolError("invalid_library_file") from None


def card_data(raw):
    """Return the V2 ``data`` dict from a bare, wrapped or V1 card."""
    if not isinstance(raw, dict):
        raise ToolError("invalid_library_file")
    data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
    if not isinstance(data.get("name"), str) or not data["name"].strip():
        raise ToolError("invalid_library_file")
    return data


def _keys(value):
    if isinstance(value, str):
        value = [part for part in value.split(",")]
    if not isinstance(value, list):
        return []
    return [k.strip() for k in value if isinstance(k, str) and k.strip()]


def _to_int(value, default=0):
    return value if type(value) is int else default


def normalize_entries(raw, book):
    """Convert a character_book or standalone lorebook to one entry shape."""
    if not isinstance(raw, dict):
        return []
    items = raw.get("entries")
    if isinstance(items, dict):
        items = list(items.values())
    if not isinstance(items, list):
        return []
    result = []
    for index, item in enumerate(items[:MAX_ENTRIES]):
        if not isinstance(item, dict) or not isinstance(item.get("content"), str):
            continue
        ext = item.get("extensions") if isinstance(item.get("extensions"), dict) else {}
        if item.get("disable") is True or item.get("enabled") is False:
            continue
        logic = ext.get("selective_logic", ext.get("selectiveLogic", item.get("selectiveLogic", 0)))
        if isinstance(logic, str):
            logic = LOGIC.get(logic.upper(), AND_ANY)
        position = item.get("position", ext.get("position", "before_char"))
        result.append({
            "book": book,
            "id": item.get("id", item.get("uid", index)),
            "comment": str(item.get("comment") or item.get("name") or "")[:200],
            "keys": _keys(item.get("keys", item.get("key"))),
            "secondary": _keys(item.get("secondary_keys", item.get("keysecondary"))),
            "content": item["content"],
            "constant": item.get("constant") is True,
            "selective": item.get("selective") is True,
            "logic": logic if logic in (AND_ANY, NOT_ALL, NOT_ANY, AND_ALL) else AND_ANY,
            "order": _to_int(item.get("insertion_order", item.get("order")), 100),
            "position": POSITION.get(position, "before"),
            "depth": max(0, min(_to_int(ext.get("depth", item.get("depth")), 4), 200)),
            "case": bool(item.get("case_sensitive", item.get("caseSensitive", ext.get("case_sensitive")))),
            "no_recurse": bool(ext.get("exclude_recursion", item.get("excludeRecursion", False))),
        })
    return result


def _match_key(key, text, case):
    if len(key) >= 2 and key.startswith("/") and key.rfind("/") > 0:
        end = key.rfind("/")
        flags = re.I if "i" in key[end + 1:] else 0
        try:
            return re.search(key[1:end], text, flags) is not None
        except re.error:
            return False
    return (key in text) if case else (key.lower() in text.lower())


def activates(entry, text):
    """Return an activation reason, or None. Constant entries always fire."""
    if entry["constant"]:
        return "constant"
    case = entry["case"]
    if not any(_match_key(k, text, case) for k in entry["keys"]):
        return None
    if entry["selective"] and entry["secondary"]:
        hits = [_match_key(k, text, case) for k in entry["secondary"]]
        logic = entry["logic"]
        ok = {AND_ANY: any(hits), NOT_ALL: not all(hits),
              NOT_ANY: not any(hits), AND_ALL: all(hits)}[logic]
        if not ok:
            return None
    return "keyword"


TRUNCATED = "\n[... truncated; read the rest with st.entry]"


def clip(entries, limit):
    """Cap each entry's text; the full text stays reachable through st.entry."""
    out = []
    for entry in entries:
        if limit and len(entry["content"]) > limit:
            entry = dict(entry, content=entry["content"][:limit] + TRUNCATED, clipped=True)
        out.append(entry)
    return out


def scan(entries, messages, *, scan_depth=4, max_chars=8000, recursive=True):
    """SillyTavern-style World Info activation.

    Scans the last ``scan_depth`` messages, then (if ``recursive``) up to three
    more passes over the content of already activated entries.  When the
    ``max_chars`` budget is exceeded, constant entries, then entries with a higher
    insertion order, are kept first.  Returns (activated, dropped).
    """
    window = "\n".join(m["content"] for m in messages[-scan_depth:]) if scan_depth else ""
    active, seen = [], set()
    pool = window
    for _ in range(4 if recursive else 1):
        fresh = []
        for number, entry in enumerate(entries):
            if number in seen:
                continue
            reason = activates(entry, pool)
            if reason:
                seen.add(number)
                fresh.append((number, dict(entry, reason=reason)))
        if not fresh:
            break
        active.extend(fresh)
        pool = window + "\n" + "\n".join(e["content"] for _, e in fresh if not e["no_recurse"])
        if not recursive:
            break
    ranked = sorted(active, key=lambda pair: (not pair[1]["constant"], -pair[1]["order"], pair[0]))
    kept, dropped, used = [], [], 0
    for number, entry in ranked:
        size = len(entry["content"])
        if used + size > max_chars:
            dropped.append(entry)
        else:
            used += size
            kept.append((number, entry))
    kept.sort(key=lambda pair: (pair[1]["order"], pair[0]))
    return [e for _, e in kept], dropped


def macros(text, char, user):
    text = re.sub(r"\{\{//.*?\}\}", "", text, flags=re.S)
    return (text.replace("{{char}}", char).replace("{{user}}", user)
            .replace("{{Char}}", char).replace("{{User}}", user))


def check_history(history):
    if not isinstance(history, list) or len(history) > MAX_HISTORY:
        raise ToolError("invalid_arguments")
    messages = []
    for item in history:
        if (not isinstance(item, dict) or item.get("role") not in ("user", "assistant", "system")
                or not isinstance(item.get("content"), str)):
            raise ToolError("invalid_arguments")
        messages.append({"role": item["role"], "content": item["content"]})
    return messages


def assemble(card, books, user, history, *, scan_depth=4, max_lore_chars=8000,
             max_history_chars=60000, recursive=True, include_greeting=True,
             max_entry_chars=3000):
    data = card_data(card)
    char = data["name"].strip()
    uname = user.get("name") or "User"
    entries = normalize_entries(data.get("character_book"), "card")
    for name, book in books:
        entries.extend(normalize_entries(book, name))
    messages = check_history(history)
    depth = scan_depth if scan_depth is not None else 4
    active, dropped = scan(clip(entries, max_entry_chars), messages, scan_depth=depth,
                           max_chars=max_lore_chars, recursive=recursive)

    def block(title, value):
        value = macros(value, char, uname).strip() if isinstance(value, str) else ""
        return f"## {title}\n{value}" if value else ""

    lore = {pos: "\n\n".join(macros(e["content"], char, uname).strip()
                             for e in active if e["position"] == pos) for pos in ("before", "after")}
    default = f"Write {char}'s next reply in a fictional chat between {char} and {uname}."
    system = "\n\n".join(part for part in (
        macros(data.get("system_prompt") or default, char, uname).strip(),
        block(f"{char}", data.get("description")),
        block(f"{uname} (persona)", user.get("description")),
        block("Personality", data.get("personality")),
        block("Scenario", data.get("scenario")),
        block("World Info", lore["before"]),
        block("World Info (continued)", lore["after"]),
        block("Example dialogue", data.get("mes_example")),
    ) if part)
    kept, size = [], 0
    for message in reversed(messages):
        size += len(message["content"])
        if size > max_history_chars and kept:
            break
        kept.append(dict(message, content=macros(message["content"], char, uname)))
    kept.reverse()
    for entry in sorted((e for e in active if e["position"] == "depth"), key=lambda e: e["order"]):
        index = max(0, len(kept) - entry["depth"])
        kept.insert(index, {"role": "system", "content": macros(entry["content"], char, uname)})
    greeting = None
    if include_greeting and not messages and isinstance(data.get("first_mes"), str):
        greeting = macros(data["first_mes"], char, uname).strip() or None
    return {
        "character": char, "user": uname, "system": system, "history": kept,
        "post_history": macros(data.get("post_history_instructions") or "", char, uname).strip(),
        "first_message": greeting,
        "activated": [{"book": e["book"], "id": e["id"], "comment": e["comment"],
                       "reason": e["reason"], "chars": len(e["content"]),
                       "clipped": bool(e.get("clipped"))} for e in active],
        "dropped_for_budget": [{"book": e["book"], "id": e["id"], "comment": e["comment"]}
                               for e in dropped],
        "stats": {"entries": len(entries), "system_chars": len(system),
                  "history_messages": len(kept), "truncated": len(kept) < len(messages)},
    }


def roll(args):
    """Dice: ``{"formula": "2d6+1"}`` or a k10 pool ``{"pool": 5, "difficulty": 6}``.

    The k10 pool follows Vampire-style rules: each die >= difficulty is a
    success, each 1 cancels a success, and a botch needs a 1 with no success.
    """
    rng = random.SystemRandom()
    if "pool" in args:
        pool, diff = args["pool"], args.get("difficulty", 6)
        if not (type(pool) is int and 0 <= pool <= 30 and type(diff) is int and 2 <= diff <= 10):
            raise ToolError("invalid_arguments")
        dice = [rng.randint(1, 10) for _ in range(pool)]
        wins = sum(d >= diff for d in dice)
        ones = sum(d == 1 for d in dice)
        net = wins - ones
        outcome = ("botch" if wins == 0 and ones else "success" if net > 0 else "failure")
        return {"mode": "k10_pool", "dice": dice, "difficulty": diff, "successes": max(net, 0),
                "ones": ones, "outcome": outcome}
    formula = args.get("formula")
    match = re.fullmatch(r"\s*(\d{1,2})d(\d{1,4})\s*(?:([+-])\s*(\d{1,5}))?\s*", formula or "")
    if not match or int(match[1]) < 1 or int(match[2]) < 2:
        raise ToolError("invalid_arguments")
    dice = [rng.randint(1, int(match[2])) for _ in range(int(match[1]))]
    bonus = int(match[4] or 0) * (-1 if match[3] == "-" else 1)
    return {"mode": "formula", "formula": formula.strip(), "dice": dice, "total": sum(dice) + bonus}


def _object(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


MESSAGE = {"type": "object", "properties": {
    "role": {"type": "string", "enum": ["user", "assistant", "system"]},
    "content": {"type": "string", "maxLength": 40000}},
    "required": ["role", "content"], "additionalProperties": False}
NAME_SCHEMA = {"type": "string", "minLength": 1, "maxLength": 100}


class SillyTavernHeadless:
    """Registers the read-only ``st.*`` tools for one library directory."""

    def __init__(self, library):
        self.library = Library(library)

    def register(self, registry):
        add = lambda name, handler, text, schema: registry.add(
            name, handler, text, schema, enabled=True, read_only=True)
        add("st.library", self.list_library,
            "List card, lorebook and persona names in the SillyTavern library.", _object({}))
        add("st.card", self.card,
            "Summarise one character card: name, greeting, embedded lore entry count.",
            _object({"card": NAME_SCHEMA}, ["card"]))
        add("st.lore", self.lore,
            "Find World Info entries triggered by a text snippet (card book plus optional lorebooks).",
            _object({"card": NAME_SCHEMA, "lorebooks": {"type": "array", "items": NAME_SCHEMA, "maxItems": 8},
                     "text": {"type": "string", "maxLength": 20000}}, ["text"]))
        add("st.assemble", self.assemble_tool,
            "Assemble the SillyTavern-style context for the next reply: system prompt "
            "(card, persona, activated World Info, examples), trimmed history, post-history "
            "instructions and first message. Pass the full chat history every turn; the "
            "caller writes the reply as the character and keeps the history.",
            _object({"card": NAME_SCHEMA,
                     "lorebooks": {"type": "array", "items": NAME_SCHEMA, "maxItems": 8},
                     "persona": NAME_SCHEMA,
                     "user_name": {"type": "string", "maxLength": 100},
                     "user_description": {"type": "string", "maxLength": 8000},
                     "history": {"type": "array", "items": MESSAGE, "maxItems": MAX_HISTORY},
                     "scan_depth": {"type": "integer", "minimum": 0, "maximum": 50},
                     "max_lore_chars": {"type": "integer", "minimum": 0, "maximum": 100000},
                     "max_history_chars": {"type": "integer", "minimum": 1000, "maximum": 400000},
                     "max_entry_chars": {"type": "integer", "minimum": 0, "maximum": 100000},
                     "recursive": {"type": "boolean"}}, ["card", "history"]))
        add("st.entry", self.entry,
            "Read one World Info entry in full, in pages of up to 8000 characters. Use it when "
            "st.assemble reports an entry as clipped.",
            _object({"card": NAME_SCHEMA, "lorebook": NAME_SCHEMA,
                     "id": {"type": ["integer", "string"]},
                     "offset": {"type": "integer", "minimum": 0}}, ["id"]))
        add("st.roll", self.roll_tool,
            "Roll dice: formula like 2d6+1, or k10 pool (pool, difficulty) with ones cancelling successes.",
            {"type": "object", "properties": {
                "formula": {"type": "string", "maxLength": 20},
                "pool": {"type": "integer", "minimum": 0, "maximum": 30},
                "difficulty": {"type": "integer", "minimum": 2, "maximum": 10}},
             "additionalProperties": False})

    def list_library(self, args):
        return {kind: self.library.names(kind) for kind in KINDS}

    def card(self, args):
        data = card_data(self.library.load("cards", args["card"]))
        book = normalize_entries(data.get("character_book"), "card")
        return {"name": data["name"], "first_message": data.get("first_mes", ""),
                "alternate_greetings": len(data.get("alternate_greetings") or []),
                "lore_entries": len(book), "tags": data.get("tags", [])[:20]
                if isinstance(data.get("tags"), list) else []}

    def _books(self, args):
        return [(n, self.library.load("lorebooks", n)) for n in args.get("lorebooks", [])]

    def lore(self, args):
        entries = []
        if "card" in args:
            entries += normalize_entries(card_data(self.library.load("cards", args["card"]))
                                         .get("character_book"), "card")
        for name, book in self._books(args):
            entries += normalize_entries(book, name)
        found, dropped = scan(entries, [{"role": "user", "content": args["text"]}], scan_depth=1)
        return {"entries": [{"book": e["book"], "id": e["id"], "comment": e["comment"],
                             "reason": e["reason"], "content": e["content"]} for e in found],
                "dropped_for_budget": len(dropped)}

    def assemble_tool(self, args):
        user = {"name": args.get("user_name"), "description": args.get("user_description")}
        if "persona" in args:
            persona = self.library.load("personas", args["persona"])
            if not isinstance(persona, dict):
                raise ToolError("invalid_library_file")
            user = {"name": user["name"] or persona.get("name"),
                    "description": user["description"] or persona.get("description")}
        return assemble(self.library.load("cards", args["card"]), self._books(args), user,
                        args["history"], scan_depth=args.get("scan_depth", 4),
                        max_lore_chars=args.get("max_lore_chars", 8000),
                        max_history_chars=args.get("max_history_chars", 60000),
                        max_entry_chars=args.get("max_entry_chars", 3000),
                        recursive=args.get("recursive", True))

    def entry(self, args):
        if ("card" in args) == ("lorebook" in args):
            raise ToolError("invalid_arguments")
        if "card" in args:
            book = card_data(self.library.load("cards", args["card"])).get("character_book")
            label = "card"
        else:
            book, label = self.library.load("lorebooks", args["lorebook"]), args["lorebook"]
        for item in normalize_entries(book, label):
            if item["id"] == args["id"]:
                offset = args.get("offset", 0)
                text = item["content"]
                return {"book": label, "id": item["id"], "comment": item["comment"],
                        "total_chars": len(text), "offset": offset,
                        "text": text[offset:offset + 8000],
                        "next": offset + 8000 if offset + 8000 < len(text) else None}
        raise ToolError("not_found")

    def roll_tool(self, args):
        return roll(args)
