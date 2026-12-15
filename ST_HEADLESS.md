# SillyTavern headless mode (alpha)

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

## Run

```bash
python -m primus_gateway --rest --tokens tokens.json --st-library ./library
```

`library/` holds `cards/*.json`, `lorebooks/*.json`, `personas/*.json` (SillyTavern
exports). Tokens: see the REST section; use a `read` scope token.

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
- Persistence of the chat (journaled append tool) and write approval are not yet
  implemented; the chat lives in the client conversation.
- No OAuth; ChatGPT "no auth" connectors must rely on the secret-URL form.
