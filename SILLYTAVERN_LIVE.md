# Live SillyTavern control (experimental)

`SILLYTAVERN_LIVE.md` describes the optional `sillytavern_live` module. It
lets a client play an **existing SillyTavern session through Primus Gateway
without opening the visible SillyTavern UI**: Gateway drives the SillyTavern
web frontend running in headless Chromium via Chrome DevTools Protocol (CDP).

## Analysis: what already exists and what this module does

| Component | What it is | Relationship to this module |
| --- | --- | --- |
| `st_headless.py`, `st.*` tools, [ST_HEADLESS.md](ST_HEADLESS.md) | Primus headless **content engine**: stateless cards/lorebooks/personas/chats reader; an external model writes replies; no ST server, no browser, **no model calls** | Kept unchanged. Not real SillyTavern control. |
| `primus_headless.py` / `primus_headless_bridge.py` (World of Primus) | Headless launcher and campaign bridge: exposes `st.*` and `mg.*` over REST/MCP; campaign journal remains authoritative; uses `st_headless` directly | Kept compatible; unchanged and not imported by this repository. |
| Primus Bridge extension inside SillyTavern | Runs in the real ST frontend; validates campaign turns, checkpoint claims, mechanics, world state and quarantine | **Not bypassed.** This module invokes native ST functions/events (`sendMessageAsUser`, `generate`, `stopGeneration`, `saveChat`), so Bridge handlers still run and can block/quarantine a turn. |
| Existing ST test harness (`narzedzia/sillytavern/testy-lokalne`, Chromium headless + CDP + local deterministic OpenAI-compatible provider) | Browser-level test harness for installed ST with isolated temporary data roots and scripted local model responses | Its pattern is reused: headless Chrome, CDP `Runtime.evaluate`, isolated data root and deterministic local provider. It is campaign-fixture-specific test tooling and is not imported as runtime code. |
| Gateway REST/MCP/Docs/Sheets transports | Deliver the same `{"op","args"}` envelope to `Gateway.handle` | Every `st.live.*` operation is registered in the normal registry, so all transports return the same JSON and error codes. |

The two SillyTavern-related modules coexist:

- `sillytavern` (`st.*`) = Primus content engine; stateless; external model is
  the narrator; no ST process.
- `sillytavern_live` (`st.live.*`) = control of a real ST frontend; ST native
  chat is the single history source; ST's configured model can generate when
  explicitly enabled, or Gateway can return prompt context for an external
  model without calling any model.

## Requirements and installation

- Python 3.10+, gateway installed (`pip install -e .`).
- A real SillyTavern installation, Node.js (for ST server) and Chrome/Chromium
  for the headless CDP frontend.
- A SillyTavern profile with at least one character and an existing chat.
- For tests/demos no ST is needed: the explicit `backend: "simulator"` uses a
  deterministic local model and in-memory ST state (never a paid provider).

Keep the ST data root **separate** from your production profile when testing or
demonstrating. The module never opens or edits the production profile by
itself; it attaches only to the explicit `st_url`/`cdp_url` loopback endpoints
or a driver supplied programmatically.

### Start ST headless (isolated profile)

Example (PowerShell; adjust paths and use a fresh temp/profile directory):

```powershell
# Isolated ST data root, never the production default-user profile
$data = "$env:TEMP\st-live-profile"
$config = "$env:TEMP\st-live-config.yaml"
@"
enableServerPlugins: false
enableUserAccounts: false
extensions:
  enabled: true
  autoUpdate: false
  models:
    autoDownload: false
enableDownloadableTokenizers: false
skipContentCheck: true
"@ | Set-Content $config

node C:\Tools\SillyTavern\server.js --configPath $config --dataRoot $data `
  --port 8000 --listen=false --enableIPv4 true --enableIPv6 false `
  --browserLaunchEnabled=false

# Headless browser with a fresh user-data-dir (no visible window, no user profile)
& "C:\Program Files\Google\Chrome\Application\chrome.exe" --headless=new `
  --remote-debugging-port=9222 --user-data-dir="$env:TEMP\st-live-chrome" `
  --disable-background-networking --no-first-run about:blank
```

Configure the model in ST normally (for deterministic local tests point ST's
Custom OpenAI endpoint at a local simulator server; no key/model is sent by
Gateway). Then start Gateway:

```powershell
python -m primus_gateway --rest --tokens C:\Private\tokens.json `
  --database C:\Private\rpc.sqlite3 `
  --module-config "sillytavern_live={\"backend\":\"cdp\",\"st_url\":\"http://127.0.0.1:8000\",\"cdp_url\":\"http://127.0.0.1:9222\",\"allow_generation\":true}"
```

Or with a JSON config file (`--module-config sillytavern_live=@C:\Private\st-live.json`):

```json
{
  "backend": "cdp",
  "st_url": "http://127.0.0.1:8000",
  "cdp_url": "http://127.0.0.1:9222",
  "allow_generation": true,
  "timeout": 10,
  "generation_timeout": 30
}
```

Simulator (tests/demo only; deterministic model, no ST/Chrome/network/paid calls):

```json
{"backend": "simulator", "allow_generation": true}
```

```powershell
python -m primus_gateway --list-tools-json `
  --module-config "sillytavern_live={\"backend\":\"simulator\",\"allow_generation\":true}"
```

`st_url`/`cdp_url` must be plain loopback URLs (`127.0.0.1`, `localhost` or
`::1`, http/https, no credentials/query/fragment). `--module-config
sillytavern_live=...` is an explicit operator activation and implicitly grants
its declared permissions. Programmatic `ModuleManager` use must grant them
explicitly:

- `sillytavern.control` — always required (connect to ST, read sessions/context,
  control the session).
- `sillytavern.generate` — required only when `allow_generation` is `true`.
  Generation may call the model configured in ST, **which may be a paid
  provider**; keep the default `false` unless you explicitly consent.

`--disable-module sillytavern_live` disables the module. No model call happens
during module load, health, listing, history, context preparation, status or
approval.

## Operations

Read-only operations are `read_only=True`; operations that change ST state are
`writes_local=True` (REST needs a `write` scope token). All return the same
shape across stdin, REST, MCP and Google Docs/Sheets.

| Operation | Scope | Arguments | Purpose / result |
| --- | --- | --- | --- |
| `st.live.health` | read | `{}` | `{available, driver, session_open?, reason?}`; checks ST HTTP `/csrf-token` and the ST page in headless Chrome |
| `st.live.profiles.list` | read | `offset?`, `limit?` (1..100) | User profiles (safe id/name/active, no credentials) and ST Connection Manager profiles (safe id/name/api/model) |
| `st.live.sessions.list` | read | `offset?`, `limit?` | Existing ST character/chat sessions (`character`, `chat`, `active`, optional `messages`), paginated |
| `st.live.session.open` | write | `character`, `chat` | Opens an **existing** ST session; missing session returns `session_not_found` (never creates a new chat) |
| `st.live.history.read` | read | `offset?`, `limit?` (1..100) | Native ST history page; message text capped at 4000 chars with `text_length`/`truncated`; exposes only gateway marker flags and `quarantined` |
| `st.live.context.prepare` | read | `{}` | Assembles ST prompt/messages for an **external model** via ST dry-run (`generate(..., dryRun=true)`); `model_called` is always `false`; no provider request is made |
| `st.live.message.send` | write | `text`, `idempotency_key?` | Sends a user message into native ST chat via `sendMessageAsUser`; marker prevents retry duplicates |
| `st.live.generate` | write | `idempotency_key?`, `timeout?` (seconds, 0..300) | Explicit generation with the model configured in ST via native `ctx.generate('normal')`; requires `allow_generation=true` and `sillytavern.generate`; returns `pending_approval` or `generating` on timeout |
| `st.live.response.read` | read | `generation_id?`, `offset?`, `limit?` (1..4000), `timeout?` (0..300) | Reads reply text in pages; optional bounded wait for an in-flight generation; statuses `generating`, `pending_approval`, `approved`, `blocked`, `failed`, `cancelled` |
| `st.live.turn.approve` | write | `turn_id` | Approves the latest gateway-generated turn idempotently; rejects `turn_quarantined`, `turn_not_latest`, `turn_not_ready`; stores only an approval marker in the ST native message |
| `st.live.generate.cancel` | write | `{}` | Calls native ST `stopGeneration`; stops the in-flight generation, leaves partial output unapproved; returns `{cancelled, status, generation_id?}` |
| `st.live.status` | read | `{}` | Availability, active session, `generating`, current/last generation and turn status, and `model.generation_enabled` (no URLs/keys) |

### Idempotency, timeout, cancellation, restart

- Gateway's durable journal still handles exact retries of the same RPC
  request ID for every operation.
- `message.send` stores `extra.primusGateway.message_id` in the native ST user
  message and returns `already_present: true` on retry with the same
  `idempotency_key` (no duplicate message).
- `generate` stores `generation_id`/`turn_id` markers in the native ST
  assistant message (or a blocked marker on the user message when a validator
  stops the attempt). Retrying the same `idempotency_key` after a timeout or
  timeout status returns the existing active/completed result and never starts
  a second model call. `timeout` only stops waiting; it does not cancel or
  silently retry the provider request.
- `turn.approve` is idempotent by `turn_id` and only changes the marker in the
  ST native message; no new messages or files are created. Retrying returns
  `already_approved: true`.
- Cancellation calls ST's native `stopGeneration`; a cancelled/partial reply is
  never approved and retrying the same generation id returns `cancelled`
  without a new provider call.
- Gateway/CDP connection loss is recovered by reconnecting to the explicit
  browser/page on the next call. After an ST/browser or Gateway restart, open
  the existing session again (`st.live.session.open`) and read native ST
  history; completed/approved turn markers live in ST messages and survive.
  An interrupted in-flight generation is not magically completed after a full
  ST restart; use a new generation id after checking status/history.

### Separation: ST model vs external model

- `st.live.generate` = **generation through the model configured in ST**.
  It is disabled by default (`allow_generation: false`), gated by a separate
  permission, explicit per call, and never retried automatically.
- `st.live.context.prepare` = **context only for an external model**. It runs
  ST's prompt-building path with `dryRun=true`, returns `format:
  "chat_messages"` (role/content list) or `"text"` prompt, and forces
  `model_called: false`. The external client writes the reply itself; Gateway
  never calls a model in this path.

## Security and compatibility

- **No competing campaign history store.** The only history is SillyTavern's
  native chat/JSONL. Gateway stores only minimal markers in the native
  `message.extra.primusGateway` field for idempotency/approval; Gateway's RPC
  journal stores only request receipts/responses as before.
- **Primus Bridge compatibility.** Native `sendMessageAsUser`, `generate`,
  `stopGeneration`, `saveChat` and event source hooks are used; Bridge
  validation/checkpoint/quarantine logic still runs and is never bypassed.
  If a validator blocks generation, the turn is `blocked`; if it sets
  `extra.primusQuarantine`, approval fails with `turn_quarantined`.
- **No hidden paid model calls.** Only explicit `st.live.generate` with
  `allow_generation: true` (and the separate permission) invokes the ST
  configured provider. No model is called by health, lists, history, context,
  status, approval, cancellation or module load. Retries with the same
  generation id are deduplicated.
- **No credential exposure.** Profiles omit keys/URLs; status/health return no
  endpoints or secrets; ST HTTP/CDP URLs are validated as plain loopback URLs.
  Gateway never reads ST secrets/config files and does not read browser
  cookies/local storage.
- **Tests isolated from production ST.** Default tests use `backend:
  "simulator"` with a deterministic local model and synthetic in-memory chats;
  no ST profile, Chrome, network or provider is touched. The optional manual
  CDP smoke used an isolated temporary `--dataRoot`, fresh Chrome
  `--user-data-dir` and a local deterministic OpenAI-compatible provider.

## Tests

```powershell
python -m unittest discover -s tests -p "test_st_live.py" -v
```

The deterministic simulator tests cover: health/profiles/sessions/open;
open → send → generate → approve → history → restart/resume; timeout and
retry without duplicate model call/messages/turns; cancellation; external
context with `model_called: false`; validation block and quarantine not
bypassed; permissions/invalid config/limits/error codes; REST, MCP and journal
consistency; CLI listing and disable.

An opt-in real ST/CDP smoke with an isolated temporary data root, fresh
headless Chrome and a local deterministic provider is provided as
`examples/st_live_cdp_smoke.py`:

```powershell
python examples/st_live_cdp_smoke.py `
  --sillytavern C:\Tools\SillyTavern `
  --chrome "C:\Program Files\Google\Chrome\Application\chrome.exe"
```

## Known limitations

- MVP operations support single-character chats via the ST frontend context;
  group chats are not exposed.
- `generate` supports action `normal` only; regenerate/swipe/continue are not
  part of this stage.
- Profile listing returns safe metadata only; switching ST user profiles is not
  a separate operation (use ST/isolated data roots).
- `st.live.session.open` requires an existing character/chat; creating new
  chats, deleting messages or editing history through Gateway is out of scope
  (use ST/Bridge).
- Context preparation relies on ST's `generate(..., dryRun=true)` hooks; ST
  extensions that perform side effects on dry-run events are trusted local code
  and outside Gateway's control.
- Real Chromium/CDP smoke requires installed ST, Node and Chrome; CI default
  uses the deterministic simulator. The manual smoke on this machine verified
  health, lists, open, history, dry-run context, send, duplicate send,
  generation through a local deterministic provider, approval, response read
  and reconnect/resume.
- Marker persistence assumes ST messages preserve unknown `extra` keys; a
  custom ST/card implementation that strips `extra.primusGateway` would lose
  retry idempotency (native history itself remains intact).
- No Python sandbox for ST extensions/plugins; trust the ST installation and
  endpoints you configure.
