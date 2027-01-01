"""Create a fresh Sheets mailbox session and start Primus Gateway.

One command does the full session setup:

* fetches ``origin`` and creates a fresh Git worktree/branch from
  ``origin/main`` (so the gateway never reads a stale checkout);
* creates a new private Google Sheets mailbox with optimal transport flags
  (compact Unicode cells, Drive spill files, adaptive polling, archiving,
  a 100 kB paging threshold and the startup ``repo-map.md``);
* optionally generates an ``agent-harness.json`` workspace configuration for
  the checkout (or uses the one supplied);
* writes a private ``session.json`` with the sheet URL and the exact gateway
  command, so the session can be restarted with ``--resume DIR``.

Run it as ``python -m primus_gateway.new_session ...`` or through the
``primus-gateway-new-session`` console script.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from . import paths
from .spill import DEFAULT_THRESHOLD
from .storage import ensure_private_directory, ensure_private_file

SHEETS_SCOPE = "https://www.googleapis.com/auth/drive.file"
SHEET_URL = "https://docs.google.com/spreadsheets/d/%s/edit"
MAX_RESPONSE_DEFAULT = 100_000
SPILL_DEFAULT = DEFAULT_THRESHOLD


class SessionError(Exception):
    """A user-fixable session setup problem; the message is safe to print."""


def slug(value, fallback="session"):
    cleaned = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    cleaned = cleaned[:32].strip("-")
    if not cleaned:
        cleaned = fallback
    if not cleaned[0].isalpha():
        cleaned = "s-" + cleaned[:30].strip("-")
    return cleaned


def _git(cwd, *args, check=True, timeout=120):
    try:
        done = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SessionError("could not run Git (%s)" % type(exc).__name__) from None
    if check and done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip().splitlines()
        suffix = ": " + detail[-1][:200] if detail else ""
        raise SessionError("git " + (args[0] if args else "command") + " failed" + suffix)
    return done


def resolve_repository(path):
    """Return the resolved top-level Git checkout of ``path``."""
    try:
        repo = Path(path).expanduser().resolve(strict=True)
    except OSError:
        raise SessionError("repository folder not found: " + str(path)) from None
    if not repo.is_dir():
        raise SessionError("repository must be a folder")
    home = Path.home().resolve()
    if repo == home or repo == Path(repo.anchor):
        raise SessionError("choose a project folder, not your home folder or a drive root")
    done = _git(repo, "rev-parse", "--show-toplevel", check=False)
    if done.returncode != 0 or not done.stdout.strip():
        raise SessionError("not a Git repository: " + str(repo))
    top = Path(done.stdout.strip()).resolve()
    _git(top, "rev-parse", "--verify", "HEAD^{commit}", check=True)
    return top


def prepare_worktree(repo, session_dir, *, base="origin/main", branch=None,
                     fetch=True, name="session", stamp=None):
    """Create ``<session_dir>/worktree`` on a new branch from ``base``."""
    if fetch:
        done = _git(repo, "fetch", "--prune", "origin", check=False, timeout=300)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or "").strip().splitlines()
            suffix = ": " + detail[-1][:200] if detail else ""
            raise SessionError("git fetch origin failed" + suffix)
    commit = _git(repo, "rev-parse", "--verify", "--quiet", base + "^{commit}",
                  check=False)
    if commit.returncode != 0 or not commit.stdout.strip():
        raise SessionError("base revision %s not found; run git fetch or pass --base"
                           % base)
    commit = commit.stdout.strip()
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    branch = branch or ("session/%s-%s" % (stamp, name))
    if _git(repo, "check-ref-format", "--branch", branch, check=False).returncode != 0:
        raise SessionError("invalid Git branch name: " + branch)
    candidate, counter = branch, 2
    while _git(repo, "show-ref", "--verify", "--quiet",
               "refs/heads/" + candidate, check=False).returncode == 0:
        candidate = "%s-%d" % (branch, counter)
        counter += 1
    branch = candidate
    worktree = session_dir / "worktree"
    _git(repo, "worktree", "add", "-q", "-b", branch, str(worktree), commit, timeout=300)
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    return {
        "worktree": str(worktree),
        "branch": branch,
        "base": base,
        "base_commit": commit,
        "head": head,
    }


def _remove_worktree(repo, info):
    if not info:
        return
    try:
        _git(repo, "worktree", "remove", "--force", info["worktree"], check=False)
        _git(repo, "branch", "-D", info["branch"], check=False)
    except SessionError:
        pass


def clean_agent_config(repo, alias):
    """A practical default workspace config for a coding session."""
    alias = slug(alias, "project")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", alias):
        alias = "project"
    python = sys.executable if len(sys.executable) <= 256 else "python"
    return {"workspaces": {alias: {
        "root": str(repo),
        "description": "Session checkout",
        "read": ["*"],
        "write": ["*"],
        "commands": [python, "git"],
        "checks": {
            "git_status": {"argv": ["git", "status", "--short", "--branch"],
                           "timeout": 30},
            "tests": {"argv": [python, "-m", "pytest", "-q"], "timeout": 600},
        },
        "timeout": 120,
        "max_output": 65536,
    }}}


def create_mailbox_for(title, oauth_client, token_file):
    """Create one fresh spreadsheet using the same OAuth cache as the worker."""
    try:
        from google.auth.transport.requests import AuthorizedSession
        from .google_auth import get_credentials
        from .google_sheets import create_mailbox
    except ImportError:
        raise SessionError('install Google dependencies with: pip install "primus-gateway[docs]"') from None
    try:
        credentials = get_credentials(
            oauth_client=str(oauth_client), token_file=str(token_file),
            scopes=[SHEETS_SCOPE],
        )
    except Exception as exc:
        raise SessionError("Google authorization failed (%s); check the OAuth "
                           "client and token cache" % type(exc).__name__) from None
    try:
        with AuthorizedSession(credentials) as session:
            return create_mailbox(session, title)
    except Exception as exc:
        raise SessionError("Google Sheets creation failed (%s)" % type(exc).__name__) from None


def _write_private_json(path, value):
    ensure_private_file(path)
    temporary = path.with_name(path.name + ".tmp")
    ensure_private_file(temporary)
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def gateway_command(session, *, spill_bytes=SPILL_DEFAULT, archive=True,
                    compact=True, allow=(), spill_folder=None):
    """The tuned gateway invocation for one session metadata dictionary."""
    command = [
        sys.executable, "-m", "primus_gateway",
        "--database", session["database"],
        "--oauth-client", session["oauth_client"],
        "--token-file", session["token_file"],
        "--sheets", session["spreadsheet_id"],
        "--sheets-max-response", str(MAX_RESPONSE_DEFAULT),
        "--sheets-spill", str(spill_bytes),
        "--adaptive-poll",
        "--repo-map", session["repo_map"],
    ]
    command.append("--compact-sheets" if compact else "--ascii-sheets")
    if archive:
        command.append("--archive-sheets")
    if spill_folder:
        command += ["--sheets-spill-folder", spill_folder]
    if session.get("worktree"):
        command += ["--worktree", session["worktree"]]
    if session.get("repo") and allow:
        command += ["--repo", session["repo"]]
        for pattern in allow:
            command += ["--allow", pattern]
    if session.get("agent_harness"):
        command += ["--module-config", "agent_harness=@" + session["agent_harness"]]
    if session.get("github"):
        command += ["--module-config", "github=@" + session["github"]]
    return command


def _session_dir(base, stamp, name):
    ensure_private_directory(base)
    candidate = base / (stamp + "-" + name)
    counter = 2
    while candidate.exists():
        candidate = base / ("%s-%s-%d" % (stamp, name, counter))
        counter += 1
    ensure_private_directory(candidate)
    return candidate


def create_session(options):
    """Prepare worktree, sheet, configs and metadata; returns the session dict."""
    oauth = options.oauth_client
    if oauth is None:
        raise SessionError("--oauth-client is required to create a new spreadsheet")
    try:
        oauth = oauth.expanduser().resolve(strict=True)
    except OSError:
        raise SessionError("OAuth desktop-client file does not exist") from None
    if not oauth.is_file():
        raise SessionError("OAuth desktop-client file must be a regular file")
    token_file = (options.token_file.expanduser().resolve() if options.token_file
                  else paths.token_file(True).expanduser().resolve())
    if token_file == oauth:
        raise SessionError("token cache and OAuth client must be different files")
    repo = resolve_repository(options.repo) if options.repo else None
    if repo and token_file.is_relative_to(repo):
        raise SessionError("keep the OAuth token cache outside the exposed repository")
    if repo and oauth.is_relative_to(repo):
        raise SessionError("keep the OAuth client outside the exposed repository")
    if options.agent_harness is not None:
        agent_path = options.agent_harness.expanduser().resolve()
        if not agent_path.is_file():
            raise SessionError("agent harness config does not exist")
        if repo and agent_path.is_relative_to(repo):
            raise SessionError("keep the agent harness config outside the exposed repository")
    else:
        agent_path = None
    if options.github_config is not None:
        github_path = options.github_config.expanduser().resolve()
        if not github_path.is_file():
            raise SessionError("GitHub config does not exist")
        if repo and github_path.is_relative_to(repo):
            raise SessionError("keep the GitHub config outside the exposed repository")
    else:
        github_path = None
    if repo and not options.no_agent and agent_path is None:
        auto_agent = True
    else:
        auto_agent = False
    if repo and not options.allow and not agent_path and not auto_agent:
        raise SessionError("pass --allow patterns or drop --no-agent so the "
                           "repository has an agent workspace")
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    name = slug(options.session_name or (repo.name if repo else "session"))
    base = (options.sessions_dir.expanduser() if options.sessions_dir
            else paths.home() / "sessions").resolve()
    if repo and (base == repo or base.is_relative_to(repo)):
        raise SessionError("keep the sessions folder outside the exposed repository")
    session_dir = _session_dir(base, stamp, name)
    title = options.title or ("Primus Gateway — %s — %s"
                              % (name, time.strftime("%Y-%m-%d %H:%M")))
    worktree_info = None
    try:
        if repo and not options.no_worktree:
            worktree_info = prepare_worktree(
                repo, session_dir, base=options.base, branch=options.branch,
                fetch=not options.no_fetch, name=name, stamp=stamp)
        if auto_agent:
            agent_path = session_dir / "agent-harness.json"
            _write_json(agent_path, clean_agent_config(repo, repo.name))
        spreadsheet = create_mailbox_for(title, oauth, token_file)
        session = {
            "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "title": title,
            "spreadsheet_id": spreadsheet,
            "mailbox_url": SHEET_URL % spreadsheet,
            "session_dir": str(session_dir),
            "database": str(session_dir / "rpc.sqlite3"),
            "repo_map": str(session_dir / "repo-map.md"),
            "oauth_client": str(oauth),
            "token_file": str(token_file),
            "repo": str(repo) if repo else None,
            "agent_harness": str(agent_path) if agent_path else None,
            "github": str(github_path) if github_path else None,
            "worktree": worktree_info["worktree"] if worktree_info else None,
            "branch": worktree_info["branch"] if worktree_info else None,
            "base_ref": options.base if worktree_info else None,
            "base_commit": worktree_info["base_commit"] if worktree_info else None,
            "head": worktree_info["head"] if worktree_info else None,
        }
        session["gateway_command"] = gateway_command(
            session, spill_bytes=options.spill_bytes,
            archive=not options.no_archive, compact=not options.ascii_cells,
            allow=tuple(options.allow), spill_folder=options.spill_folder)
        _write_private_json(session_dir / "session.json", session)
        return session
    except Exception:
        _remove_worktree(repo, worktree_info)
        shutil.rmtree(session_dir, ignore_errors=True)
        raise


def load_session(path):
    try:
        session_dir = Path(path).expanduser().resolve(strict=True)
        session = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SessionError("no readable session.json in " + str(path)) from None
    if (not isinstance(session, dict)
            or not isinstance(session.get("gateway_command"), list)
            or not session["gateway_command"]):
        raise SessionError("session.json does not contain a gateway command")
    worktree = session.get("worktree")
    if isinstance(worktree, str) and not Path(worktree).is_dir():
        raise SessionError("the session worktree no longer exists: " + worktree)
    return session


def _print_ready(session):
    print("Mailbox: " + session["mailbox_url"], flush=True)
    print("Session: " + session["session_dir"], flush=True)
    print("Repo map: " + session["repo_map"] + " (written at gateway startup)", flush=True)
    if session.get("worktree"):
        print("Worktree: %s (branch %s from %s)" % (
            session["worktree"], session["branch"], session["base_ref"]), flush=True)
    if session.get("agent_harness"):
        print("Agent harness: " + session["agent_harness"], flush=True)
    print("Resume later: python -m primus_gateway.new_session --resume "
          + session["session_dir"], flush=True)


def main(argv=None, *, report=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--resume", type=Path,
                        help="Start the gateway again from an existing session folder")
    parser.add_argument("--repo", type=Path, help="Git repository to expose")
    parser.add_argument("--oauth-client", type=Path,
                        help="Google OAuth desktop-client JSON (required for a new sheet)")
    parser.add_argument("--token-file", type=Path,
                        help="OAuth token cache (default: the normal Sheets token cache)")
    parser.add_argument("--allow", action="append", default=[],
                        help="Allowed repository pattern for the Git module; repeatable")
    parser.add_argument("--agent-harness", type=Path,
                        help="Existing agent_harness JSON config (default: generated)")
    parser.add_argument("--github-config", type=Path,
                        help="Existing github module JSON config")
    parser.add_argument("--sessions-dir", type=Path,
                        help="Parent folder for new sessions (default: ~/.primus-gateway/sessions)")
    parser.add_argument("--session-name", help="Short folder/branch/title suffix")
    parser.add_argument("--title", help="Title for the new Google spreadsheet")
    parser.add_argument("--base", default="origin/main",
                        help="Git base revision for the fresh worktree (default: origin/main)")
    parser.add_argument("--branch", help="Branch name for the fresh worktree")
    parser.add_argument("--no-fetch", action="store_true",
                        help="Do not run git fetch --prune origin before creating the worktree")
    parser.add_argument("--no-worktree", action="store_true",
                        help="Use the configured checkout directly instead of a fresh worktree")
    parser.add_argument("--no-agent", action="store_true",
                        help="Do not generate an agent-harness workspace configuration")
    parser.add_argument("--spill-bytes", type=int, default=SPILL_DEFAULT,
                        help="Drive spill threshold in bytes (default %d, 0 disables)" % SPILL_DEFAULT)
    parser.add_argument("--spill-folder", help="Optional Drive folder ID for spilled responses")
    parser.add_argument("--no-archive", action="store_true",
                        help="Disable automatic Sheets archiving")
    parser.add_argument("--ascii-cells", action="store_true",
                        help="Use legacy ASCII response cells instead of compact Unicode")
    parser.add_argument("--dry-run", action="store_true",
                        help="Prepare everything and print the gateway command without starting it")
    args = parser.parse_args(argv)
    if not 0 <= args.spill_bytes <= 1_000_000:
        parser.error("--spill-bytes must be between 0 and 1000000")
    try:
        if args.resume is not None:
            session = load_session(args.resume)
            print("Resuming session: " + session["session_dir"], flush=True)
        else:
            session = create_session(args)
            _print_ready(session)
        command = session["gateway_command"]
        if args.dry_run:
            rendered = (subprocess.list2cmdline(command) if os.name == "nt"
                        else _shell_join(command))
            print("Gateway command: " + rendered, flush=True)
            return 0
        print("Starting gateway (Ctrl+C stops it)...", flush=True)
        try:
            return subprocess.call(command)
        except KeyboardInterrupt:
            return 130
        except OSError as exc:
            raise SessionError("could not start the gateway (%s)" % type(exc).__name__) from None
    except SessionError as exc:
        print("error: " + str(exc), file=sys.stderr, flush=True)
        return 2


def _shell_join(command):
    import shlex
    return shlex.join([str(item) for item in command])


if __name__ == "__main__":
    raise SystemExit(main())
