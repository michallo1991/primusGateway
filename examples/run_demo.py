"""Offline Primus Gateway demo on a synthetic, non-Primus repository.

The script copies ``examples/demo_repo`` to a temporary directory, initializes
a local Git repository there, and sends a few stdin RPC requests through the
real gateway. It needs only Python's standard library and Git; no network,
Google credentials, model calls or private data are involved.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEMO_REPO = HERE / "demo_repo"
ROOT = HERE.parent


def request(request_id, payload):
    return "REQUEST-%s: %s" % (request_id, json.dumps(payload, ensure_ascii=False))


def run_demo():
    git = shutil.which("git")
    if not git:
        raise RuntimeError("Git is required for the repository demo.")
    with tempfile.TemporaryDirectory(prefix="primus-gateway-demo-") as tmp:
        base = Path(tmp)
        repo = base / "northwind-field-notes"
        shutil.copytree(DEMO_REPO, repo)
        env = {**os.environ, "PRIMUS_GATEWAY_HOME": str(base / "gateway-home")}
        git_env = {**env, "GIT_TERMINAL_PROMPT": "0"}
        subprocess.run([git, "-C", str(repo), "init", "-q"], check=True, env=git_env)
        subprocess.run([git, "-C", str(repo), "config", "user.name", "Demo Author"],
                       check=True, env=git_env)
        subprocess.run([git, "-C", str(repo), "config", "user.email", "demo@example.invalid"],
                       check=True, env=git_env)
        subprocess.run([git, "-C", str(repo), "add", "."], check=True, env=git_env)
        subprocess.run([git, "-C", str(repo), "commit", "-q", "-m", "Initial Northwind notes"],
                       check=True, env=git_env)
        lines = [
            request("demo-ping", {"op": "system.ping"}),
            request("demo-tools", {"op": "tools.list"}),
            request("demo-head", {"op": "tools.call",
                                   "args": {"tool": "git.head", "arguments": {}}}),
        ]
        process = subprocess.run(
            [sys.executable, "-m", "primus_gateway",
             "--repo", str(repo), "--allow", "README.md",
             "--allow", "docs/*.md", "--allow", "notes/*.md",
             "--database", str(base / "gateway-home" / "journal.sqlite3")],
            input="\n".join(lines) + "\n", text=True, capture_output=True,
            cwd=str(ROOT), env=env, timeout=30, check=True,
        )
        answers = {}
        for line in process.stdout.splitlines():
            if not line.startswith("RESPONSE-"):
                continue
            name, payload = line[len("RESPONSE-"):].split(": ", 1)
            answers[name] = json.loads(payload)
        sha = answers["demo-head"]["result"]["sha"]

        def call(request_id, tool, arguments):
            response = subprocess.run(
                [sys.executable, "-m", "primus_gateway",
                 "--repo", str(repo), "--allow", "README.md",
                 "--allow", "docs/*.md", "--allow", "notes/*.md",
                 "--database", str(base / "gateway-home" / "journal.sqlite3")],
                input=request(request_id, {"op": "tools.call",
                                           "args": {"tool": tool, "arguments": arguments}}) + "\n",
                text=True, capture_output=True, cwd=str(ROOT), env=env, timeout=30, check=True,
            )
            answer = next(line for line in response.stdout.splitlines() if line.startswith("RESPONSE-"))
            return json.loads(answer.split(": ", 1)[1])

        tree = call("demo-tree", "git.tree", {"sha": sha})["result"]["paths"]
        readme = call("demo-readme", "git.read", {"sha": sha, "path": "README.md"})["result"]["text"]
        search = call("demo-search", "git.search",
                      {"sha": sha, "query": "station"})["result"]["matches"]
        denied = call("demo-denied", "git.read", {"sha": sha, "path": "private/secret.md"})
        return {
            "ping": answers["demo-ping"], "tools": answers["demo-tools"],
            "sha": sha, "tree": tree, "readme": readme, "matches": len(search),
            "denied": denied,
        }


def main():
    result = run_demo()
    print("SHA:", result["sha"])
    print("README:", result["readme"].splitlines()[0])
    print("Tree:", ", ".join(result["tree"]))
    print("Matches for 'station':", result["matches"])
    print("Denied path:", result["denied"])
    if "Northwind Field Notes" not in result["readme"]:
        raise SystemExit("README content was not returned.")
    print("Demo OK")


if __name__ == "__main__":
    main()
