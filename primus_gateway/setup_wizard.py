"""First-run setup wizard: ``primus-gateway-setup``.

Turns "I have a repository and an AI client" into a working local gateway:
it checks the installation, validates what you want to expose, creates a
private Bearer token, writes launcher scripts and client configuration
snippets, and (optionally) starts the gateway once to prove it answers.

Design rules:

* Local-first and read-only by default: loopback only, a ``read`` token, a
  narrow explicit ``--allow`` list.
* Secrets never reach the terminal. Tokens are written only to private files
  inside the data directory; the screen shows the file names.
* The wizard never edits other applications' configuration files. It writes
  snippets you copy yourself.
* Nothing is written to the exposed repository.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import VERSION_LABEL, paths
from .diagnostics import diagnose, ready
from .storage import ensure_private_directory, ensure_private_file
from .tokens import create as create_token

DEFAULT_PORT = 8080
NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
SENSITIVE_HINTS = (".env", ".pem", ".key", "id_rsa", "secret", "credential", "token", "password")


class SetupError(Exception):
    """A problem the user can fix; the message is safe to print."""


# --------------------------------------------------------------------------
# Validation helpers (pure, unit-tested)
# --------------------------------------------------------------------------

def validate_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not 1 <= len(name) <= 48 or any(char not in NAME_CHARS for char in name):
        raise SetupError("setup name: 1-48 letters, digits, underscores or hyphens")
    return name


def validate_allow(patterns) -> tuple[list[str], list[str]]:
    """Return ``(patterns, warnings)`` for ``--allow`` globs.

    Patterns use fnmatch semantics, where ``*`` also crosses ``/``. A pattern
    made only of wildcards would expose the whole repository, so it is refused.
    """
    cleaned, warnings = [], []
    for raw in patterns:
        pattern = (raw or "").strip().replace("\\", "/")
        if not pattern or "\0" in pattern or len(pattern) > 4096:
            raise SetupError("empty or invalid allow pattern")
        if pattern.startswith("/") or (len(pattern) > 1 and pattern[1] == ":") or ".." in pattern.split("/"):
            raise SetupError("allow patterns are paths inside the repository (no absolute paths or '..'): " + raw)
        if not pattern.strip("*/"):
            raise SetupError("pattern '" + raw + "' would expose the whole repository; name specific files or folders")
        lowered = pattern.lower()
        if any(hint in lowered for hint in SENSITIVE_HINTS):
            warnings.append("'" + pattern + "' looks like it may match credentials or secrets")
        elif "*" in pattern:
            warnings.append("'" + pattern + "': '*' also matches across subfolders; check what it exposes")
        if pattern not in cleaned:
            cleaned.append(pattern)
    if not cleaned:
        raise SetupError("at least one --allow pattern is required for a repository")
    return cleaned, warnings


def check_repository(path: str) -> Path:
    repo = Path(path).expanduser()
    try:
        repo = repo.resolve(strict=True)
    except OSError:
        raise SetupError("repository folder not found: " + path) from None
    if not repo.is_dir():
        raise SetupError("repository must be a folder")
    if repo == Path(repo.anchor) or repo == Path.home().resolve():
        raise SetupError("choose a project folder, not a drive root or your home folder")
    storage = paths.home().resolve()
    if storage == repo or storage.is_relative_to(repo):
        raise SetupError("the data folder (" + str(storage) + ") must not be inside the exposed repository")
    git = shutil.which("git")
    if not git:
        raise SetupError("Git is required for repository access but was not found on PATH")
    try:
        done = subprocess.run([git, "-C", str(repo), "rev-parse", "--verify", "HEAD^{commit}"],
                              capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        raise SetupError("could not run git in " + str(repo)) from None
    if done.returncode != 0:
        raise SetupError("not a Git repository with at least one commit: " + str(repo))
    return repo


def check_library(path: str) -> Path:
    library = Path(path).expanduser()
    try:
        library = library.resolve(strict=True)
    except OSError:
        raise SetupError("SillyTavern library folder not found: " + path) from None
    if not library.is_dir():
        raise SetupError("library must be a folder")
    if not any((library / sub).is_dir() for sub in ("cards", "lorebooks", "personas")):
        raise SetupError("library needs at least one of the subfolders cards/, lorebooks/, personas/")
    storage = paths.home().resolve()
    if storage == library or storage.is_relative_to(library):
        raise SetupError("the data folder must not be inside the library")
    return library


def free_port(preferred: int, host: str = "127.0.0.1") -> int:
    """Return ``preferred`` if it can be bound, else the next free port."""
    if not 1024 <= preferred <= 65535:
        raise SetupError("port must be between 1024 and 65535")
    for port in range(preferred, min(preferred + 50, 65536)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((host, port))
            except OSError:
                continue
            return port
    raise SetupError("no free port found near " + str(preferred))


# --------------------------------------------------------------------------
# Plan -> files
# --------------------------------------------------------------------------

def build_plan(*, name, repo, allow, library, chats, port) -> dict:
    """Validate the answers and compute everything that will be written."""
    name = validate_name(name)
    if not repo and not library:
        raise SetupError("expose at least one thing: a repository (--repo/--allow) or a SillyTavern library")
    warnings: list[str] = []
    repo_path = None
    if repo:
        repo_path = check_repository(repo)
        allow, extra = validate_allow(allow or [])
        warnings += extra
    elif allow:
        raise SetupError("--allow only applies together with --repo")
    library_path = check_library(library) if library else None
    if chats and not library_path:
        raise SetupError("--st-chats needs --st-library")
    port = free_port(port)
    directory = paths.home() / "setup" / name
    scopes = ["read", "write"] if chats else ["read"]
    args = ["--rest", "--tokens", str(directory / "tokens.json"), "--host", "127.0.0.1", "--port", str(port)]
    if repo_path:
        args += ["--repo", str(repo_path)]
        for pattern in allow:
            args += ["--allow", pattern]
    if library_path:
        args += ["--st-library", str(library_path)]
        if chats:
            args += ["--st-chats"]
    return {
        "name": name, "directory": directory, "port": port, "scopes": scopes,
        "repo": repo_path, "allow": allow or [], "library": library_path, "chats": bool(chats),
        "command": [sys.executable, "-m", "primus_gateway"] + args,
        "url": "http://127.0.0.1:%d" % port, "warnings": warnings,
    }


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def launcher_powershell(command) -> str:
    return ("# Starts Primus Gateway (" + VERSION_LABEL + "). Stop it with Ctrl+C.\r\n"
            "& " + " ".join(_ps_quote(part) for part in command) + "\r\n")


def launcher_shell(command) -> str:
    return ("#!/bin/sh\n# Starts Primus Gateway (" + VERSION_LABEL + "). Stop it with Ctrl+C.\n"
            "exec " + " ".join(shlex.quote(part) for part in command) + "\n")


def client_snippets(plan, token) -> dict[str, str]:
    """Client configuration text containing the real token (private files only)."""
    mcp = plan["url"] + "/mcp"
    generic = {"url": mcp, "headers": {"Authorization": "Bearer " + token}}
    return {
        "client-claude-code.txt": (
            "# Claude Code: run this once in a terminal, then restart Claude Code.\n"
            "claude mcp add --transport http primus-" + plan["name"] + " " + mcp
            + ' --header "Authorization: Bearer ' + token + '"\n'),
        "client-generic-mcp.json": json.dumps({"mcpServers": {"primus-" + plan["name"]: generic}}, indent=2) + "\n",
        "client-rest.txt": (
            "REST base URL : " + plan["url"] + "/api/v1\n"
            "Auth header   : Authorization: Bearer " + token + "\n"
            "OpenAPI spec  : " + plan["url"] + "/api/v1/openapi.json   (no auth)\n"
            "Call a tool   : POST /api/v1/call  {\"tool\": \"git.head\", \"arguments\": {}}\n"),
    }


def write_setup(plan, *, force=False) -> dict:
    """Create the private setup folder. Returns the token (for verification only)."""
    directory = plan["directory"]
    if directory.exists() and any(directory.iterdir()) and not force:
        raise SetupError("setup '" + plan["name"] + "' already exists in " + str(directory)
                         + " (choose another --name or pass --force to replace it)")
    ensure_private_directory(directory)
    entry = create_token(path=directory / "tokens.json", scopes=plan["scopes"], force=True)
    token = entry["token"]
    files = {"start.ps1": launcher_powershell(plan["command"]), "start.sh": launcher_shell(plan["command"])}
    files.update(client_snippets(plan, token))
    for filename, text in files.items():
        target = ensure_private_file(directory / filename)
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        if filename == "start.sh" and os.name != "nt":
            os.chmod(target, 0o700)
    return {"token": token, "files": sorted(files)}


# --------------------------------------------------------------------------
# Verification: really start the gateway and talk to it
# --------------------------------------------------------------------------

def _get(url, token=None, timeout=3):
    request = urllib.request.Request(url)
    if token:
        request.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read().decode("utf-8", "replace")


def verify(plan, token, *, wait=20.0) -> list[tuple[str, bool, str]]:
    """Start the gateway as a child process, probe it, and stop it again."""
    results: list[tuple[str, bool, str]] = []
    process = subprocess.Popen(plan["command"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL)
    try:
        base = plan["url"]
        deadline = time.monotonic() + wait
        healthy = False
        while time.monotonic() < deadline and process.poll() is None:
            try:
                healthy = _get(base + "/api/v1/health")[0] == 200
            except (OSError, urllib.error.URLError):
                time.sleep(0.4)
                continue
            break
        results.append(("gateway starts and answers /health", healthy, base))
        if not healthy:
            return results
        try:
            _get(base + "/api/v1/tools")
            rejected = False
        except urllib.error.HTTPError as exc:
            rejected = exc.code == 401
        except OSError:
            rejected = False
        results.append(("requests without a token are refused (401)", rejected, ""))
        try:
            status, body = _get(base + "/api/v1/tools", token)
            names = json.loads(body).get("tools", [])
            results.append(("your token lists tools", status == 200 and bool(names), ", ".join(names[:6])))
        except (OSError, ValueError, urllib.error.URLError) as exc:
            results.append(("your token lists tools", False, type(exc).__name__))
        return results
    finally:
        if os.name == "nt" and process.poll() is None:
            # The venv python.exe launcher runs the interpreter as a child, so
            # terminate() alone can leave the gateway listening after the
            # launcher exits. Kill the whole process tree instead.
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=8, creationflags=flags,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=8)


# --------------------------------------------------------------------------
# Interactive flow
# --------------------------------------------------------------------------

def _ask(question, default=None):
    suffix = " [" + default + "]" if default else ""
    try:
        answer = input(question + suffix + ": ").strip()
    except EOFError:
        raise SetupError("input ended; run with --repo/--allow for non-interactive use") from None
    return answer or (default or "")


def _yes(question, default=True):
    answer = _ask(question + (" (Y/n)" if default else " (y/N)")).lower()
    return default if not answer else answer.startswith("y")


def interactive_answers(out=print) -> dict:
    out("Primus Gateway " + VERSION_LABEL + " - first-run setup")
    out("Everything stays on this computer. Press Ctrl+C at any time to cancel.\n")
    repo = library = None
    allow: list[str] = []
    chats = False
    if _yes("Expose a Git repository to your AI client (read-only)?"):
        while True:
            try:
                repo = str(check_repository(_ask("Path to the repository folder")))
                break
            except SetupError as exc:
                out("  ! " + str(exc))
        out("List the files or folders the AI may read, e.g.  README.md  docs/*  src/app.py")
        out("Start narrow; you can add more later. Never include secrets.")
        while True:
            raw = _ask("Allowed patterns (separated by spaces)")
            try:
                allow, warnings = validate_allow(shlex.split(raw, posix=(os.name != "nt")))
                for warning in warnings:
                    out("  ! warning: " + warning)
                break
            except (SetupError, ValueError) as exc:
                out("  ! " + str(exc))
    if _yes("Use a SillyTavern library (character cards / lorebooks)?", default=False):
        while True:
            try:
                library = str(check_library(_ask("Path to the library folder")))
                break
            except SetupError as exc:
                out("  ! " + str(exc))
        chats = _yes("Let the AI save chats into the library? (needs a token that can write)", default=False)
    name = _ask("Name for this setup", "default")
    return {"name": name, "repo": repo, "allow": allow, "library": library, "chats": chats}


def print_summary(plan, written, results, out=print):
    directory = plan["directory"]
    out("\nSetup '" + plan["name"] + "' written to " + str(directory))
    out("  token scopes : " + ", ".join(plan["scopes"]) + " (token stored only in the private files below)")
    if plan["repo"]:
        out("  repository   : " + str(plan["repo"]) + "  allow: " + " ".join(plan["allow"]))
    if plan["library"]:
        out("  ST library   : " + str(plan["library"]) + ("  (chat writes ON)" if plan["chats"] else ""))
    if results:
        out("\nSelf-test:")
        for label, passed, detail in results:
            out("  [" + ("ok" if passed else "FAIL") + "] " + label + (" - " + detail if detail else ""))
    out("\nNext steps:")
    start = "start.ps1" if os.name == "nt" else "start.sh"
    out("  1. Start the gateway:   " + str(directory / start))
    out("  2. Connect a client - copy the snippet for your client (contains your token, keep it private):")
    for filename in written["files"]:
        if filename.startswith("client-"):
            out("       " + str(directory / filename))
    out("  3. Anything wrong? run:  python -m primus_gateway --diagnose")
    if plan["library"] or plan["repo"]:
        out("\nThe gateway listens on 127.0.0.1 only. Remote clients need an HTTPS tunnel; see docs/TRANSPORTS.md.")


def main(argv=None, out=print) -> int:
    parser = argparse.ArgumentParser(prog="primus-gateway-setup", description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", help="Git repository to expose (read-only)")
    parser.add_argument("--allow", action="append", default=[], metavar="PATTERN",
                        help="path pattern the AI may read (repeatable)")
    parser.add_argument("--st-library", dest="library", help="SillyTavern library folder")
    parser.add_argument("--st-chats", action="store_true", help="allow saving chats (creates a write token)")
    parser.add_argument("--name", default=None, help="setup name (default: 'default')")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--force", action="store_true", help="replace an existing setup of the same name")
    parser.add_argument("--no-verify", action="store_true", help="do not start the gateway for a self-test")
    args = parser.parse_args(argv)
    try:
        report = diagnose()
        if not ready(report):
            raise SetupError("Python 3.10 or newer is required (found " + report["python"]["version"] + ")")
        if args.repo or args.library:
            answers = {"name": args.name or "default", "repo": args.repo, "allow": args.allow,
                       "library": args.library, "chats": args.st_chats}
        else:
            if not sys.stdin.isatty():
                raise SetupError("no terminal; pass --repo/--allow or --st-library for non-interactive use")
            answers = interactive_answers(out)
            if args.name:
                answers["name"] = args.name
        plan = build_plan(port=args.port, **answers)
        for warning in plan["warnings"]:
            out("warning: " + warning)
        written = write_setup(plan, force=args.force)
        results = [] if args.no_verify else verify(plan, written["token"])
        print_summary(plan, written, results, out)
        return 0 if all(passed for _, passed, _ in results) else 1
    except SetupError as exc:
        print("Error: " + str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print("Error: " + str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nCancelled; nothing further was written.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
