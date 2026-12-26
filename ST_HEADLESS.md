# SillyTavern headless mode (alpha)

> This is the Primus **content engine** (`st.*` tools): stateless, no
> SillyTavern server/UI and no model calls. For experimental control of a
> **real running SillyTavern frontend** (sessions, native generation, context
> dry-run), see [SILLYTAVERN_LIVE.md](SILLYTAVERN_LIVE.md) and the separate
> `sillytavern_live` module (`st.live.*`).

Use SillyTavern content - character cards, World Info/lorebooks, personas, chat
history - from any client, with no SillyTavern server or browser UI. The gateway
does the deterministic work; **the connected model (ChatGPT, Gemini, a CLI) is
the narrator** and writes every reply itself. The gateway never calls a model.

```
ChatGPT / any MCP or REST client  --HTTPS-->  primus-gateway --rest  -->  st.* tools  -->  library dir
        (writes the replies, keeps the chat)                 (journaled, read-only)       cards/ lorebooks/ personas/
```

## Tools (all read-only)

| Tool | Purpose |
|---|---|
| `st.library` | List cards, lorebooks, personas |
| `st.card` | Name, first message, lore entry count |
| `st.lore` | Which World Info entries a text snippet triggers |
| `st.assemble` | Full context for the next reply: system prompt, activated World Info, trimmed history, post-history instructions, first message |
| `st.entry` | Read one World Info entry in full, paged (8000 chars), when `st.assemble` marks it `clipped` |
| `st.roll` | `2d6+1` formulas or k10 pools (ones cancel successes). Journaled: replaying a request ID replays the roll |

The engine is stateless: the client sends the whole chat history to
`st.assemble` each turn. Compatibility with SillyTavern: keyword and `/regex/i`
keys, selective logic (AND_ANY, NOT_ALL, NOT_ANY, AND_ALL), constant entries,
recursive scanning, before/after/at-depth placement, character budget, `{{char}}`
and `{{user}}` macros, V2 cards with embedded `character_book`, standalone
lorebook exports. **Not implemented:** sticky/cooldown/delay, inclusion groups,
vector matching, scripts, regex scripts, presets (prompt order) and swipes.

### Chat storage (opt-in writes)

With `--st-chats` (requires `--st-library`) four more tools appear under
`<library>/chats/<name>.jsonl`, in SillyTavern's own JSONL chat format:

| Tool | Scope | Purpose |
|---|---|---|
| `st.chat.list`, `st.chat.read` | read | List chats, read messages (paged) |
| `st.chat.open` | write | Create a chat for a card, or return the existing one |
| `st.chat.append` | write | Append 1-8 messages; `expected_count` must match the stored count |

`st.assemble` then takes `chat` instead of `history`, so the model only sends
the new messages. Append-only: nothing is rewritten or deleted, files are 0600,
capped at 20 MB, names are validated (no paths). `expected_count` makes retries
safe: a repeated append fails with `count_mismatch` instead of duplicating turns.
Write tools need a token with the `write` scope; without `--st-chats` they do not
exist. The files open in SillyTavern and feed its stenogram importers, so
campaign canon still goes through your normal reviewed save path; the gateway
never commits anywhere.

## Run

```bash
python -m primus_gateway --rest --tokens tokens.json --st-library ./library
```

`library/` holds `cards/*.json`, `lorebooks/*.json`, `personas/*.json` (SillyTavern
exports). Create a private REST token file with
`python -m primus_gateway.tokens create --output tokens.json --scopes read`;
see [INSTALL.md](INSTALL.md) and [docs/TRANSPORTS.md](docs/TRANSPORTS.md).

### MCP (ChatGPT developer mode and other MCP clients)

`POST /mcp` speaks MCP streamable HTTP (JSON responses; `initialize`, `ping`,
`tools/list`, `tools/call`). Tool names use `_` (`st_assemble`). ChatGPT needs a
public HTTPS URL: keep the listener on loopback and expose it through a tunnel
that terminates TLS (Tailscale Funnel, Cloudflare Tunnel). Clients that cannot
send a Bearer header can use `https://host/mcp/t/<token>`; the token then sits in
the URL (visible in proxy logs), so use a dedicated read-only token and rotate it.
Plan availability of ChatGPT connectors changes; check OpenAI's current help.

### REST / GPT Actions

`POST /api/v1/call` with `{"tool": "st.assemble", "arguments": {...}}` and the
generated `/api/v1/openapi.json` work as before. Custom GPTs are being retired by
OpenAI, so MCP is the preferred route.

## Suggested play loop for the model

1. `st.assemble(card, history=[])` - show `first_message`, adopt `system`.
2. Each turn: append the player's message, call `st.assemble` with the full
   history, answer in character following `system` and `post_history`.
3. For checks call `st.roll`; narrate the outcome.

## Security

Read-only tools, journaled, loopback by default. The library may hold private
campaign data: whoever holds a token can read all of it. Anything the model
reads goes to the client's provider (for ChatGPT, OpenAI). Keep private campaigns
out of connectors you do not trust.

## Known limits / next steps

- Size control: each entry is clipped to `max_entry_chars` (default 3000) and the
  lore total to `max_lore_chars` (default 8000); constant entries count too.
  Clipped entries are flagged and readable in full through `st.entry`. A real
  campaign card (2 MB of lore, 12 constant entries up to 278 kB) is thus reduced
  from ~200 kB to the configured budget; raise the limits for large-context models.
- Chat storage is local and append-only; no rewind/swipe, and no link to a
  campaign's own turn journal (that stays in the campaign's tooling).
- No OAuth; ChatGPT "no auth" connectors must rely on the secret-URL form.
