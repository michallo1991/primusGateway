# One-command Sheets session (`primus-gateway-new-session`)

`primus_gateway.new_session` creates a fresh Google Sheets mailbox and starts a
gateway with the optimized transport settings in one step:

```powershell
python -m primus_gateway.new_session `
  --repo C:\Projects\Example `
  --oauth-client C:\Private\oauth-client.json `
  --allow "src/*" --allow "tests/*"
```

Or, after installation, `primus-gateway-new-session ...` does the same.

## What it does

1. Runs `git fetch --prune origin` in the repository and creates a fresh
   worktree on a new `session/...` branch from `origin/main` (so the gateway
   never reads a stale checkout).
2. Creates a new private spreadsheet (the normal Sheets OAuth token cache is
   reused; the first run opens the browser for consent).
3. Writes an `agent-harness.json` workspace for the repository unless you pass
   `--agent-harness PATH` or `--no-agent`. The generated workspace is bound to
   the original repository path and the gateway `--worktree` option moves it to
   the fresh worktree; it allows read/write in the checkout, `python` and `git`
   commands, and has `git_status` and `tests` (`python -m pytest -q`) check
   presets.
4. Creates the session folder `~/.primus-gateway/sessions/<UTC-stamp>-<name>/`
   (or `--sessions-dir`) containing `rpc.sqlite3`, `session.json`, the
   worktree and the startup `repo-map.md`.
5. Starts the gateway with:

   - `--sheets <new-id>`, `--sheets-max-response 100000`
   - compact Unicode response cells and `--sheets-spill 15000`
   - `--adaptive-poll` and `--archive-sheets`
   - `--repo-map <session>/repo-map.md`
   - `--worktree <session>/worktree`
   - `--repo`/`--allow` when you pass `--allow` patterns (Git module)
   - your `--agent-harness` / `--github-config` module configs

The command prints the new mailbox URL, the session folder and the resume
command. Everything needed to restart is saved in `session.json`:

```powershell
python -m primus_gateway.new_session --resume C:\Users\you\.primus-gateway\sessions\20270101-120000-example
```

`--resume` does not create another spreadsheet or worktree; it starts the
stored gateway command again. `--dry-run` prepares the session (worktree,
spreadsheet, configs and `session.json`) and prints the command without
starting the gateway.

## Useful options

| Option | Meaning |
| --- | --- |
| `--repo PATH` | Git repository to expose in the new session. |
| `--oauth-client PATH` | Google OAuth desktop-client JSON (required for a new sheet). |
| `--allow PATTERN` | Allow list for the Git module; repeatable. Without it the Git module is not enabled, but the generated agent workspace and worktree are still available. |
| `--agent-harness PATH` | Use your own agent harness config instead of the generated one. |
| `--github-config PATH` | Add the GitHub module (`github.*`) to the session. |
| `--sessions-dir PATH` | Parent folder for sessions; default `~/.primus-gateway/sessions`. |
| `--session-name NAME` | Short suffix for the folder, branch and default sheet title. |
| `--title TEXT` | Custom spreadsheet title. |
| `--base REV` | Git base revision; default `origin/main`. |
| `--branch NAME` | Custom worktree branch; default `session/<stamp>-<name>`. |
| `--no-fetch` | Do not run `git fetch`; use the locally known `origin/main`. |
| `--no-worktree` | Serve the repository checkout directly (no new worktree). |
| `--no-agent` | Do not generate `agent-harness.json`. |
| `--spill-bytes N` | Drive spill threshold; default 15000, `0` disables spill files. |
| `--spill-folder ID` | Optional Drive folder for spilled responses. |
| `--no-archive` | Disable automatic archival of old answered mailbox rows. |
| `--ascii-cells` | Use legacy ASCII response cells instead of compact Unicode. |
| `--token-file PATH` | Custom OAuth token cache; default is the normal Sheets token cache. |
| `--dry-run` | Prepare everything and print the command without starting the gateway. |
| `--resume DIR` | Restart the gateway from an existing session folder. |

The generated session folder and `session.json` are created with private
permissions where the operating system supports them. Keep the OAuth client
and token cache outside the exposed repository. If anything fails before the
gateway starts, the new worktree branch is removed and an error is printed
without a traceback.
