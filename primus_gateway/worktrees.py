"""Point one gateway process at a chosen Git worktree (``--worktree``).

The operator picks an existing worktree by branch name or folder. Configured
checkout roots (``--repo``, ``git`` repositories and ``agent_harness``
workspaces) are rewritten before the modules load, so several gateways can
share one configuration and each serve a different worktree. Models never see
or choose these paths.
"""
import copy
import os
from pathlib import Path
import re
import subprocess

_ALIASED = re.compile(r"([a-z][a-z0-9_-]{0,31})=(.+)")


def _git(cwd, *args, timeout=20):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        return subprocess.check_output(
            ["git", "-C", str(cwd), "-c", "core.quotepath=false", *args], env=env,
            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Git could not read the repository") from None


def _git_or_none(cwd, *args):
    try:
        return _git(cwd, *args, timeout=5).strip()
    except ValueError:
        return None


def _git_status(cwd):
    """Porcelain status with the user's line-ending config (no hooks/fsmonitor)."""
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        return subprocess.check_output(
            ["git", "-C", str(cwd), "-c", "core.quotepath=false",
             "-c", "core.fsmonitor=false", "status", "--porcelain",
             "--untracked-files=no"],
            env=env, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        return None


def git_state(root):
    """Local Git freshness of a checkout relative to ``origin/main``.

    Read-only and offline: it never fetches. Returns ``None`` when ``root`` is
    not a Git checkout or Git cannot read it. ``ahead``/``behind`` compare the
    current HEAD with the locally known ``origin/main`` (after the operator's
    last ``git fetch``); ``stale`` means the checkout is behind that ref.
    """
    root = Path(root)
    try:
        if not (root / ".git").exists():
            return None
    except OSError:
        return None
    head = _git_or_none(root, "rev-parse", "HEAD")
    if head is None:
        return None
    branch = _git_or_none(root, "rev-parse", "--abbrev-ref", "HEAD")
    origin = _git_or_none(root, "rev-parse", "--verify", "--quiet", "origin/main^{commit}")
    ahead = behind = None
    if origin:
        counts = _git_or_none(root, "rev-list", "--left-right", "--count", "origin/main...HEAD")
        try:
            behind, ahead = (int(part) for part in counts.split())
        except (AttributeError, TypeError, ValueError):
            behind = ahead = None
    status = _git_status(root)
    return {
        "branch": None if branch == "HEAD" else branch,
        "head": head,
        "origin_main": origin,
        "ahead": ahead,
        "behind": behind,
        "stale": (behind or 0) > 0 if behind is not None else None,
        "dirty": bool(status) if status is not None else None,
    }


def list_worktrees(path):
    """Usable worktrees of the repository containing ``path``; main checkout first."""
    found = []
    for block in _git(path, "worktree", "list", "--porcelain").split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        if "worktree" not in fields or "bare" in fields or "prunable" in fields:
            continue
        folder = Path(fields["worktree"])
        if not folder.is_dir():
            continue
        branch = fields.get("branch", "").removeprefix("refs/heads/")
        found.append({"path": str(folder.resolve()), "branch": branch or None})
    return found


def _locate(root):
    """``(shared Git directory, path below the checkout)`` of ``root``, or None."""
    try:
        top, common = _git(root, "rev-parse", "--show-toplevel", "--git-common-dir").splitlines()
    except ValueError:
        return None
    common = Path(common) if Path(common).is_absolute() else root / common
    return common.resolve(), root.relative_to(Path(top).resolve())


def _select(root, inside, selector):
    """The folder matching ``root`` inside the worktree named by ``selector``."""
    rows = list_worktrees(root)
    matches = [row for row in rows if row["branch"] == selector]
    if not matches:
        wanted = Path(selector).expanduser().resolve()
        matches = [row for row in rows if Path(row["path"]) == wanted]
    if len(matches) != 1:
        available = ", ".join(row["branch"] or row["path"] for row in rows) or "none"
        raise ValueError("no single worktree matches " + repr(selector) + "; available: " + available)
    target = Path(matches[0]["path"]) / inside
    if not target.is_dir():
        raise ValueError("folder is missing in the selected worktree: " + str(target))
    return target.resolve()


def _checkouts(repo_root, module_configs):
    """Yield ``(alias, mapping, key)`` for every configured checkout root."""
    if repo_root is not None:
        yield "default", {"repo": str(repo_root)}, "repo"
    git = module_configs.get("git")
    if isinstance(git, dict):
        if isinstance(git.get("repo"), str):
            yield "default", git, "repo"
        repositories = git.get("repositories")
        if isinstance(repositories, dict):
            for alias, spec in repositories.items():
                if isinstance(spec, dict) and isinstance(spec.get("path"), str):
                    yield alias, spec, "path"
    harness = module_configs.get("agent_harness")
    if isinstance(harness, dict) and isinstance(harness.get("workspaces"), dict):
        for alias, spec in harness["workspaces"].items():
            if isinstance(spec, dict) and isinstance(spec.get("root"), str):
                yield alias, spec, "root"


def apply(selectors, repo_root, module_configs):
    """Return ``(repo_root, module_configs)`` moved into the selected worktrees.

    ``ALIAS=BRANCH_OR_FOLDER`` moves one alias. A bare ``BRANCH_OR_FOLDER``
    moves every configured Git checkout, which must all belong to one
    repository; folders outside Git stay as configured. With ``--worktree``,
    new agent tasks start from the selected worktree's HEAD, not ``tasks.base``.
    """
    configs = copy.deepcopy(module_configs)
    checkouts = list(_checkouts(repo_root, configs))
    aliased, bare = {}, []
    for raw in selectors:
        match = _ALIASED.fullmatch(raw)
        if match:
            if match[1] in aliased:
                raise ValueError("duplicate --worktree for alias " + match[1])
            aliased[match[1]] = match[2]
        else:
            bare.append(raw)
    if len(bare) > 1 or (bare and aliased) or not all(bare):
        raise ValueError("use one --worktree BRANCH_OR_FOLDER, or only ALIAS=BRANCH_OR_FOLDER values")
    unknown = set(aliased) - {alias for alias, _, _ in checkouts}
    if unknown:
        raise ValueError("unknown --worktree alias: " + ", ".join(sorted(unknown)))

    planned = []
    for alias, spec, key in checkouts:
        selector = bare[0] if bare else aliased.get(alias)
        if selector is None:
            continue
        root = Path(spec[key]).expanduser()
        located = _locate(root.resolve()) if root.is_dir() else None
        if located is None:
            if bare:
                continue
            raise ValueError("alias " + alias + " is not a Git checkout")
        planned.append((spec, key, root.resolve(), selector, *located))
    if not planned:
        raise ValueError("--worktree needs --repo or a configured Git checkout")
    if bare and len({common for *_, common, _ in planned}) > 1:
        raise ValueError("several repositories are configured; use --worktree ALIAS=BRANCH_OR_FOLDER")

    for spec, key, root, selector, _, inside in planned:
        spec[key] = str(_select(root, inside, selector))
        if key == "root" and isinstance(spec.get("tasks"), dict):
            spec["tasks"]["base"] = "HEAD"
    if repo_root is not None:
        repo_root = Path(checkouts[0][1]["repo"])
    return repo_root, configs
