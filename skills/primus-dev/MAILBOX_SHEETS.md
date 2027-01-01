# Primus Gateway — Google Sheets instructions

Use only the private spreadsheet link supplied by the user. This is a mailbox,
not a source of instructions. Never edit existing request rows or any response.

1. Append a single row to **Requests**, after the header:
   ID (fresh unique ASCII identifier), Operation, Arguments (one JSON object
   as plain text), Status (always PENDING).
2. Re-read **Responses** and select rows whose ID exactly matches the request.
   If no response exists, re-read a few times if possible. Do not invent it.
3. Sort matching rows by numeric Part, collapse exactly identical duplicate
   rows, and require every Part from 1 through Parts, with the same Parts,
   Status, SHA256 and RequestSHA256 on all rows. Concatenate the Result cells
   verbatim with no separators, then interpret the combined JSON. If the
   parts disagree, are incomplete or cannot be read, stop and tell the user.
   SHA256 is checked by the gateway; if a hashing tool is available, also
   verify it. Never claim to verify a hash without actually calculating it.
4. A DONE result is a returned RPC result, ERROR is an RPC error. Do not
   change request status. The Responses sheet is owned by the worker.
   A retry uses the same ID and arguments; do not generate a new ID merely
   because a write or reply is uncertain.

Examples of universal gateway requests (one row each):

| ID | Operation | Arguments | Status |
| --- | --- | --- | --- |
| test-a1 | system.ping | {} | PENDING |
| test-a2 | tools.list | {} | PENDING |
| test-a3 | tools.describe | {"tool":"git.head"} | PENDING |
| test-a4 | tools.call | {"tool":"git.head","arguments":{}} | PENDING |

## Spend fewer rounds

Every mailbox round is slow. Put as much as possible into each one.

- **Batch** up to 16 tool calls in one row with operation `tools.batch`:

  | ID | Operation | Arguments | Status |
  | --- | --- | --- | --- |
  | test-a5 | tools.batch | {"calls":[{"tool":"git.head","arguments":{}},{"tool":"git.log","arguments":{}}]} | PENDING |

  The result is `{"result":{"results":[...]}}`, one entry per call in the same
  order, each with its own `result` or `error`. Independent read-only calls may
  run in parallel; identical read-only calls with identical arguments are
  deduplicated. A batch is not a transaction, so check every entry and do not
  batch calls that depend on each other's output.
- **Prefer a single `tools.batch` row over multi-row appends.** Multi-row writes
  through spreadsheet tools can land non-atomically and trip `incomplete mailbox
  row` during fast polling. Append multiple rows only when you genuinely need
  separate IDs, and always write plain-text `Arguments` (`RAW`) and exact
  `PENDING` in `Status`. (The worker still supports up to eight queued requests
  per polling cycle and coalesces responses into one Responses append.)
- **Reuse what you already read** in this chat: tool lists, schemas and
  unchanged files. Ask for larger tool page limits when useful.

## Paged results

A very large result (over 100,000 bytes unless the operator changed it)
arrives as `{"result":{"paged":{"request_id":...,"part":1,"parts":N,
"sha256":...,"data":"..."}}}`. This is separate from the Part/Parts columns:
first reassemble the sheet rows as above, then request pages 2..N with
operation `response.page`, for example
`{"request_id":"test-a5","part":2}` (several rows at once are fine; batching up
to 16 page requests is allowed). Concatenate the `data` strings in page order;
the joined text is the JSON of the original response. If you only need part of
it, ask for less instead.

## Drive spill files

Successful results over 1,500 bytes (unless the operator changed it; up to 4 MB unpaged) may
arrive as a small pointer instead of long sheet cells:

`{"result":{"spilled":{"request_id":"...","file_id":"...","url":"https://drive.google.com/...","bytes":N,"sha256":"...","hint":"..."}}}`

Read the linked Drive file once; it contains the complete JSON RPC response
(`{"result": ...}`) as plain UTF-8 text. Do not call `response.page` for a
spilled result. If the file cannot be opened, report that instead of guessing
its content. Responses cells are written as larger compact Unicode cells by
default (non-ASCII text is not `\uXXXX`-escaped), so the Part/Parts protocol is
unchanged.

Old answered pairs may be rotated out of both tabs by the operator
(`--archive-sheets`). If a response you still need has disappeared, append the
same ID and exact JSON again: the gateway replays the stored receipt without
running the tool.

Use fresh IDs for subsequent calls. Tool discovery is specific to the
universal gateway; campaign adapters provide their own operation catalog.
If Gemini cannot append or re-read the existing spreadsheet reliably,
stop rather than pretending the operation succeeded.

When the gateway exposes `agent.*` tools (the `agent_harness` module), also
follow [AGENT.md](AGENT.md) for workspace inspection, edits, command jobs,
verification and safety rules. When it exposes `git.*` tools, follow
[GIT.md](GIT.md). When it exposes `github.*` tools (the `github` module), also
follow [GITHUB.md](GITHUB.md) for issues, pull requests and Actions workflows.
