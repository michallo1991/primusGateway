# Offline demo

This demo proves the standalone gateway on a synthetic repository unrelated to
World of Primus. It uses only Python's standard library and Git; no Google
account, model, network connection or private data are involved.

```bash
python examples/run_demo.py
```

The script copies [`examples/demo_repo`](../examples/demo_repo) (a fictional
"Northwind Field Notes" repository) into a temporary directory, initializes a
local Git repository and a temporary private gateway home, then runs the real
gateway over stdin with explicit committed-HEAD path allowlists:

1. `system.ping`
2. `tools.list`
3. `git.head`, `git.tree`, `git.read`
4. `git.search` for `station`
5. a denied read of `private/secret.md` (outside the allowlist)

Expected output ends with:

```text
Matches for 'station': 8
Denied path: {'error': 'path_denied'}
Demo OK
```

The exact match count can vary if the sample repository text changes. The
purpose is to show that the same journaled RPC core, policy checks and
read-only Git adapter used by REST/MCP/Google transports work without any
external account. See [TRANSPORTS.md](TRANSPORTS.md) for the other transports.
