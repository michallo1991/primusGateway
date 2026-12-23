import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from primus_gateway import git_repositories
from primus_gateway.builtin_modules import GitModule
from primus_gateway.core import Gateway, Registry, ToolError, encode
from primus_gateway.git_repositories import GitRepositories
from primus_gateway.modules import ModuleManager
from primus_gateway.rest import RestGateway, generate_token


def git(cwd, *args, input=None):
    return subprocess.run(
        ["git", "-C", str(cwd), *args], input=input, check=True,
        capture_output=True, timeout=30).stdout


def init_repo(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q")
    git(root, "checkout", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    return root


def write(root, relative, content):
    path = Path(root) / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))


def commit(root, message):
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD").decode().strip()


def load_git(config, permissions=None, policy=None):
    registry = Registry(policy=policy)
    manager = ModuleManager(
        registry,
        permissions=GitModule.permissions if permissions is None else permissions)
    manager.add(GitModule(), config)
    manager.load()
    return manager, registry


def call(registry, tool, **arguments):
    return registry.call("tools.call", {"tool": tool, "arguments": arguments})


def tool_error(test, registry, tool, code, **arguments):
    with test.assertRaises(ToolError) as caught:
        call(registry, tool, **arguments)
    test.assertEqual(caught.exception.code, code)


class GitModuleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        base = Path(cls.temp.name)

        alpha = cls.alpha = base / "alpha"
        init_repo(alpha)
        write(alpha, "README.md", "Alpha v1\ncommon needle in readme\n")
        write(alpha, "src/app.py", "\n".join("needle line %d" % i for i in range(1, 21)) + "\n")
        write(alpha, "docs/guide.md", "Guide v1\n")
        write(alpha, "notes/a.md", "Note A\n")
        write(alpha, "notes/sub/b.md", "Note B\n")
        write(alpha, "big.txt", "x" * 300_000 + "\n")
        write(alpha, "binary.bin", b"bin\x00data\n")
        write(alpha, "credentials.json", '{"secret":"must not be exposed"}\n')
        cls.alpha_initial = commit(alpha, "initial")
        git(alpha, "tag", "v1.0")
        git(alpha, "branch", "feature", cls.alpha_initial)

        write(alpha, "README.md", "Alpha v2\ncommon needle in readme\n")
        write(alpha, "docs/guide.md", "Guide v2\n")
        write(alpha, "docs/guide2.md", "Guide two\n")
        git(alpha, "add", "-A")
        git(alpha, "commit", "-q", "-m", "second")
        cls.alpha_second = git(alpha, "rev-parse", "HEAD").decode().strip()
        git(alpha, "tag", "v2.0")

        write(alpha, "README.md", "Alpha v2\ncommon needle in readme\nthird line\n")
        cls.alpha_third = commit(alpha, "third")

        with open(alpha / "src/app.py", "a", encoding="utf-8") as handle:
            handle.write("needle line 21\n")
        cls.alpha_fourth = commit(alpha, "fourth")
        git(alpha, "tag", "latest")
        git(alpha, "branch", "release", cls.alpha_fourth)

        with open(alpha / "docs/guide.md", "a", encoding="utf-8") as handle:
            handle.write("final\n")
        cls.alpha_head = commit(alpha, "fifth")

        beta = cls.beta = base / "beta"
        init_repo(beta)
        write(beta, "README.md", "Beta only\nbeta marker\n")
        write(beta, "lib/util.py", "beta marker util\n")
        cls.beta_head = commit(beta, "beta initial")
        git(beta, "tag", "beta-1")

        cls.config = {
            "repositories": {
                "beta": {"path": str(beta), "allow": ["README.md", "lib/**"],
                         "description": "Beta repository"},
                "alpha": {
                    "path": str(alpha),
                    "allow": ["README.md", "src/**", "docs/**", "notes/**",
                              "big.txt", "binary.bin", "credentials.json"],
                    "description": "Alpha repository",
                },
            }
        }
        cls.manager, cls.registry = load_git(cls.config)
        assert cls.manager.report()[0]["status"] == "enabled", cls.manager.report()

    def test_multi_repo_registration_reports_and_read_only_flags(self):
        report = self.manager.report()[0]
        self.assertEqual(report["status"], "enabled")
        self.assertEqual(report["error"], None)
        expected = {
            "git.repos", "git.head", "git.status", "git.read", "git.files",
            "git.show", "git.search", "git.log", "git.diff", "git.branches", "git.tags",
        }
        self.assertEqual(set(report["operations"]), expected)
        for name in expected:
            entry = self.registry.tools[name]
            self.assertTrue(entry[1]["read_only"], name)
            self.assertFalse(entry[1]["writes_local"], name)
            self.assertTrue(entry[2], name)

    def test_repository_listing_hides_paths_and_supports_pagination(self):
        result = call(self.registry, "git.repos")
        self.assertEqual(result["total"], 2)
        self.assertEqual([row["alias"] for row in result["repositories"]], ["alpha", "beta"])
        self.assertEqual(result["repositories"][0]["description"], "Alpha repository")
        self.assertTrue(all(row["read_only"] for row in result["repositories"]))
        encoded = encode(result)
        self.assertNotIn(str(self.alpha), encoded)
        self.assertNotIn(str(self.beta), encoded)
        self.assertNotIn("README.md", encoded)
        first = call(self.registry, "git.repos", offset=0, limit=1)
        self.assertEqual(len(first["repositories"]), 1)
        self.assertEqual(first["next"], 1)
        second = call(self.registry, "git.repos", offset=1, limit=1)
        self.assertEqual([row["alias"] for row in second["repositories"]], ["beta"])
        self.assertIsNone(second["next"])
        self.assertEqual(second["repositories"][0]["description"], "Beta repository")

    def test_repository_alias_controls_access_and_isolation(self):
        alpha_text = call(self.registry, "git.read", repo="alpha", path="README.md")
        beta_text = call(self.registry, "git.read", repo="beta", path="README.md")
        self.assertIn("Alpha", alpha_text["text"])
        self.assertIn("Beta", beta_text["text"])
        self.assertEqual(call(self.registry, "git.head", repo="alpha")["sha"], self.alpha_head)
        self.assertEqual(call(self.registry, "git.head", repo="beta")["sha"], self.beta_head)
        # File only in beta is not visible through alpha even with a shared name.
        tool_error(self, self.registry, "git.read", "path_denied",
                   repo="alpha", path="lib/util.py")
        tool_error(self, self.registry, "git.read", "path_unavailable",
                   repo="beta", path="lib/missing.py")
        # Requests cannot supply a filesystem path as repository selector.
        tool_error(self, self.registry, "git.status", "repository_not_found",
                   repo="c:/not-an-alias")
        # A real path is never an alias either; the code depends only on its length,
        # which differs between platforms (temporary directories are long on Windows).
        path = str(self.alpha)
        tool_error(self, self.registry, "git.status",
                   "invalid_arguments" if len(path) > 64 else "repository_not_found",
                   repo=path)
        tool_error(self, self.registry, "git.status", "invalid_arguments", repo="a" * 65)
        tool_error(self, self.registry, "git.status", "repository_not_found", repo="missing")
        tool_error(self, self.registry, "git.status", "invalid_arguments", repo=123)

    def test_status_filters_allowlist_and_paginates(self):
        clean = call(self.registry, "git.status", repo="beta")
        self.assertTrue(clean["clean"])
        self.assertEqual(clean["entries"], [])
        self.assertEqual(clean["branch"], "main")
        self.assertFalse(clean["detached"])
        self.assertEqual(clean["head"], self.beta_head)
        self.assertEqual(clean["total"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            root = init_repo(Path(tmp) / "dirty")
            write(root, "README.md", "one\n")
            write(root, "src/a.py", "a\n")
            commit(root, "initial")
            write(root, "README.md", "modified\n")
            write(root, "src/new.py", "new\n")
            write(root, "secret.txt", "must stay hidden\n")
            write(root, "credentials.json", "{}\n")
            config = {"repositories": {"dirty": {
                "path": str(root), "allow": ["README.md", "src/**", "credentials.json"]}}}
            manager, registry = load_git(config)
            self.assertEqual(manager.report()[0]["status"], "enabled")
            full = call(registry, "git.status", repo="dirty")
            self.assertFalse(full["clean"])
            paths = [row["path"] for row in full["entries"]]
            self.assertEqual(paths, ["README.md", "src/new.py"])
            # secret.txt is outside the allowlist; credentials.json is blocked by name.
            self.assertNotIn("secret.txt", paths)
            self.assertNotIn("credentials.json", paths)
            self.assertEqual(full["counts"], {"modified": 1, "untracked": 1})
            page = call(registry, "git.status", repo="dirty", offset=0, limit=1)
            self.assertEqual(len(page["entries"]), 1)
            self.assertEqual(page["next"], 1)
            second = call(registry, "git.status", repo="dirty", offset=1, limit=1)
            self.assertEqual(second["entries"][0]["path"], "src/new.py")
            self.assertIsNone(second["next"])
            tool_error(self, registry, "git.status", "invalid_arguments",
                       repo="dirty", limit=51)
            tool_error(self, registry, "git.status", "invalid_arguments",
                       repo="dirty", offset=-1)

    def test_read_pagination_large_files_and_limits(self):
        first = call(self.registry, "git.read", repo="alpha", path="big.txt",
                     offset=0, limit=4000)
        self.assertEqual(first["size"], 300001)
        self.assertEqual(len(first["text"]), 4000)
        self.assertEqual(first["next"], 4000)
        self.assertTrue(first["truncated"])
        second = call(self.registry, "git.read", repo="alpha", path="big.txt",
                      offset=first["next"], limit=4000)
        self.assertEqual(second["offset"], 4000)
        self.assertEqual(second["next"], 8000)
        tail = call(self.registry, "git.read", repo="alpha", path="big.txt",
                    offset=299990, limit=4000)
        self.assertEqual(len(tail["text"]), 11)
        self.assertIsNone(tail["next"])
        self.assertFalse(tail["truncated"])
        with mock.patch.object(git_repositories, "MAX_FILE_BYTES", 1000):
            tool_error(self, self.registry, "git.read", "file_too_large",
                       repo="alpha", path="big.txt")
        tool_error(self, self.registry, "git.read", "invalid_arguments",
                   repo="alpha", path="README.md", limit=4001)
        tool_error(self, self.registry, "git.read", "not_text",
                   repo="alpha", path="binary.bin")
        tool_error(self, self.registry, "git.read", "path_denied",
                   repo="alpha", path="../alpha/README.md")
        tool_error(self, self.registry, "git.read", "path_denied",
                   repo="alpha", path=".git/config")
        tool_error(self, self.registry, "git.read", "path_denied",
                   repo="alpha", path="credentials.json")
        tool_error(self, self.registry, "git.read", "path_denied",
                   repo="alpha", path="secret.txt")

    def test_files_listing_directories_revisions_and_pagination(self):
        root = call(self.registry, "git.files", repo="alpha")
        names = [(row["path"], row["type"]) for row in root["entries"]]
        self.assertEqual(names, [
            ("README.md", "file"), ("big.txt", "file"), ("binary.bin", "file"),
            ("docs", "dir"), ("notes", "dir"), ("src", "dir"),
        ])
        self.assertEqual(root["total"], 6)
        self.assertNotIn("credentials.json", [row["path"] for row in root["entries"]])
        page = call(self.registry, "git.files", repo="alpha", offset=2, limit=2)
        self.assertEqual([row["path"] for row in page["entries"]], ["binary.bin", "docs"])
        self.assertEqual(page["next"], 4)
        docs = call(self.registry, "git.files", repo="alpha", path="docs")
        self.assertEqual([(row["path"], row["type"]) for row in docs["entries"]], [
            ("docs/guide.md", "file"), ("docs/guide2.md", "file"),
        ])
        old = call(self.registry, "git.files", repo="alpha", path="docs", revision="v1.0")
        self.assertEqual([row["path"] for row in old["entries"]], ["docs/guide.md"])
        self.assertEqual(old["sha"], self.alpha_initial)
        recursive = call(self.registry, "git.files", repo="alpha", recursive=True)
        lookup = {row["path"]: row["type"] for row in recursive["entries"]}
        self.assertEqual(lookup["src/app.py"], "file")
        self.assertEqual(lookup["src"], "dir")
        self.assertEqual(lookup["notes/sub"], "dir")
        self.assertEqual(lookup["notes/sub/b.md"], "file")
        self.assertNotIn("credentials.json", lookup)
        exact = call(self.registry, "git.files", repo="alpha", path="src/app.py")
        self.assertEqual([row["path"] for row in exact["entries"]], ["src/app.py"])
        tool_error(self, self.registry, "git.files", "path_denied",
                   repo="alpha", path="../docs")
        tool_error(self, self.registry, "git.files", "path_denied",
                   repo="alpha", path=".git")
        tool_error(self, self.registry, "git.files", "invalid_arguments",
                   repo="alpha", limit=51)

    def test_show_reads_specific_revision_branch_tag_and_commit(self):
        for revision in ("v1.0", self.alpha_initial):
            result = call(self.registry, "git.show", repo="alpha",
                          revision=revision, path="README.md")
            self.assertIn("Alpha v1", result["text"])
            self.assertEqual(result["sha"], self.alpha_initial)
            self.assertEqual(result["revision"], revision)
        head = call(self.registry, "git.show", repo="alpha",
                    revision="HEAD", path="README.md")
        self.assertIn("third line", head["text"])
        self.assertEqual(head["sha"], self.alpha_head)
        feature = call(self.registry, "git.show", repo="alpha",
                       revision="feature", path="README.md")
        self.assertIn("Alpha v1", feature["text"])
        beta = call(self.registry, "git.show", repo="beta",
                    revision="beta-1", path="lib/util.py")
        self.assertIn("beta marker util", beta["text"])
        paged = call(self.registry, "git.show", repo="alpha", revision="v1.0",
                     path="big.txt", offset=0, limit=100)
        self.assertEqual(len(paged["text"]), 100)
        self.assertEqual(paged["next"], 100)
        tool_error(self, self.registry, "git.show", "invalid_revision",
                   repo="alpha", revision="../HEAD", path="README.md")
        tool_error(self, self.registry, "git.show", "invalid_revision",
                   repo="alpha", revision="-RF", path="README.md")
        tool_error(self, self.registry, "git.show", "revision_unavailable",
                   repo="alpha", revision="no-such-ref", path="README.md")
        tool_error(self, self.registry, "git.show", "path_denied",
                   repo="alpha", revision="HEAD", path="credentials.json")

    def test_search_content_pagination_limits_and_filtering(self):
        first = call(self.registry, "git.search", repo="alpha", query="NEEDLE LINE")
        self.assertEqual(len(first["matches"]), 8)
        self.assertEqual(first["next"], 8)
        self.assertEqual(first["query"], "needle line")
        self.assertTrue(all(m["path"] == "src/app.py" for m in first["matches"]))
        second = call(self.registry, "git.search", repo="alpha", query="needle line",
                      offset=8)
        self.assertEqual(len(second["matches"]), 8)
        self.assertEqual(second["next"], 16)
        rest = call(self.registry, "git.search", repo="alpha", query="needle line",
                    offset=16, limit=20)
        self.assertEqual(len(rest["matches"]), 5)
        self.assertIsNone(rest["next"])
        # Large/binary files are skipped; files outside allowlist are never read.
        self.assertGreaterEqual(first["skipped_files"], 1)
        self.assertNotIn("credentials.json", encode(first))
        beta = call(self.registry, "git.search", repo="beta", query="beta marker")
        self.assertEqual({m["path"] for m in beta["matches"]}, {"README.md", "lib/util.py"})
        scoped = call(self.registry, "git.search", repo="alpha", query="guide", path="docs")
        self.assertTrue(scoped["matches"])
        self.assertTrue(all(m["path"].startswith("docs/") for m in scoped["matches"]))
        old = call(self.registry, "git.search", repo="alpha", query="Alpha v1", revision="v1.0")
        self.assertEqual(len(old["matches"]), 1)
        tool_error(self, self.registry, "git.search", "path_denied",
                   repo="alpha", query="needle", path="../src")
        tool_error(self, self.registry, "git.search", "invalid_arguments",
                   repo="alpha", query="   ")
        tool_error(self, self.registry, "git.search", "invalid_arguments",
                   repo="alpha", query="needle", limit=21)
        tool_error(self, self.registry, "git.search", "invalid_arguments",
                   repo="alpha", query="needle", offset=10001)

    def test_log_diff_pagination_and_revision_checks(self):
        first = call(self.registry, "git.log", repo="alpha", limit=2)
        self.assertEqual(len(first["commits"]), 2)
        self.assertEqual(first["commits"][0]["subject"], "fifth")
        self.assertEqual(first["commits"][1]["subject"], "fourth")
        self.assertEqual(first["next"], 2)
        second = call(self.registry, "git.log", repo="alpha", offset=2, limit=2)
        self.assertEqual([c["subject"] for c in second["commits"]], ["third", "second"])
        self.assertEqual(second["next"], 4)
        old = call(self.registry, "git.log", repo="alpha", revision="v1.0", limit=5)
        self.assertEqual([c["sha"] for c in old["commits"]], [self.alpha_initial])
        for commit in first["commits"]:
            self.assertEqual(set(commit), {"sha", "author", "date", "subject"})
        tool_error(self, self.registry, "git.log", "invalid_arguments",
                   repo="alpha", limit=21)

        diff = call(self.registry, "git.diff", repo="alpha", base="v1.0",
                    path="README.md")
        self.assertEqual(diff["base"], self.alpha_initial)
        self.assertEqual(diff["sha"], self.alpha_head)
        self.assertIn("-Alpha v1", diff["diff"])
        self.assertIn("+Alpha v2", diff["diff"])
        self.assertIn("+third line", diff["diff"])
        self.assertEqual(diff["files"], 1)
        self.assertIsNone(diff["next"])
        self.assertFalse(diff["truncated"])
        page = call(self.registry, "git.diff", repo="alpha", base="v1.0",
                    path="README.md", offset=0, limit=10)
        self.assertEqual(len(page["diff"]), 10)
        self.assertEqual(page["next"], 10)
        self.assertTrue(page["truncated"])
        later = call(self.registry, "git.diff", repo="alpha", base="v1.0",
                     path="README.md", offset=10, limit=10)
        self.assertEqual(later["offset"], 10)
        self.assertEqual(page["diff"] + later["diff"],
                         diff["diff"][:20])
        all_paths = call(self.registry, "git.diff", repo="alpha", base="v1.0")
        self.assertGreaterEqual(all_paths["files"], 3)
        tool_error(self, self.registry, "git.diff", "base_not_ancestor",
                   repo="alpha", base="HEAD", revision="v1.0")
        tool_error(self, self.registry, "git.diff", "path_denied",
                   repo="alpha", base="v1.0", path="credentials.json")
        tool_error(self, self.registry, "git.diff", "revision_unavailable",
                   repo="alpha", base="no-such-ref")

    def test_branches_and_tags_pagination(self):
        branches = call(self.registry, "git.branches", repo="alpha")
        self.assertEqual([b["name"] for b in branches["branches"]],
                         ["feature", "main", "release"])
        self.assertEqual(branches["total"], 3)
        first = call(self.registry, "git.branches", repo="alpha", limit=2)
        self.assertEqual([b["name"] for b in first["branches"]], ["feature", "main"])
        self.assertEqual(first["next"], 2)
        second = call(self.registry, "git.branches", repo="alpha", offset=2, limit=2)
        self.assertEqual([b["name"] for b in second["branches"]], ["release"])
        self.assertIsNone(second["next"])
        tags = call(self.registry, "git.tags", repo="alpha")
        self.assertEqual([t["name"] for t in tags["tags"]], ["latest", "v1.0", "v2.0"])
        beta_tags = call(self.registry, "git.tags", repo="beta")
        self.assertEqual([t["name"] for t in beta_tags["tags"]], ["beta-1"])
        tool_error(self, self.registry, "git.tags", "invalid_arguments",
                   repo="alpha", limit=51)

    def test_symlinks_and_gitlinks_are_never_followed_or_exposed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = init_repo(Path(tmp) / "links")
            write(root, "README.md", "safe readme\n")
            base_sha = commit(root, "base")
            blob = git(root, "hash-object", "-w", "--stdin",
                       input=b"../outside-secret.txt").decode().strip()
            git(root, "update-index", "--add", "--cacheinfo", "120000", blob, "link.txt")
            git(root, "update-index", "--add", "--cacheinfo", "160000",
                base_sha, "submodule")
            git(root, "commit", "-q", "-m", "symlink fixture")
            config = {"repositories": {"links": {
                "path": str(root), "allow": ["README.md", "link.txt", "submodule"]}}}
            manager, registry = load_git(config)
            self.assertEqual(manager.report()[0]["status"], "enabled")
            files = call(registry, "git.files", repo="links", recursive=True)
            self.assertEqual([(row["path"], row["type"]) for row in files["entries"]],
                             [("README.md", "file")])
            tool_error(self, registry, "git.read", "path_unavailable",
                       repo="links", path="link.txt")
            tool_error(self, registry, "git.show", "path_unavailable",
                       repo="links", revision="HEAD", path="link.txt")
            tool_error(self, registry, "git.read", "path_unavailable",
                       repo="links", path="submodule")
            search = call(registry, "git.search", repo="links", query="outside-secret")
            self.assertEqual(search["matches"], [])
            self.assertNotIn("link.txt", encode(files))

    def test_invalid_configuration_and_missing_permissions(self):
        manager, registry = load_git(self.config, permissions=[])
        report = manager.report()[0]
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["error"], "missing_permissions")
        self.assertEqual(report["missing_permissions"],
                         ["repository.read", "process.exec"])
        self.assertFalse(any(name.startswith("git.") for name in registry.tools))

        manager, registry = load_git(self.config, permissions=["repository.read"])
        self.assertEqual(manager.report()[0]["error"], "missing_permissions")
        self.assertEqual(manager.report()[0]["missing_permissions"], ["process.exec"])

        invalid_configs = [
            {"repositories": {}},
            {"repositories": {"Bad": {"path": str(self.alpha), "allow": ["README.md"]}}},
            {"repositories": {"a": {"path": str(Path(self.temp.name) / "missing"),
                                    "allow": ["README.md"]}}},
            {"repositories": {"a": {"path": str(self.beta), "allow": []}}},
            {"repositories": {"a": {"path": str(self.beta), "allow": ["../escape"]}}},
            {"repositories": {"a": {"path": str(self.beta), "allow": ["README.md"],
                                    "extra": True}}},
            {"repo": str(self.beta), "allow": ["README.md"], "repositories": {}},
            {"repo": str(self.beta)},
            {"allow": ["README.md"]},
            {},
            [],
        ]
        for config in invalid_configs:
            with self.subTest(config=config):
                manager, registry = load_git(config)
                row = manager.report()[0]
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["error"], "invalid_config")
                self.assertFalse(any(name.startswith("git.") for name in registry.tools))

    def test_legacy_single_repository_config_keeps_old_operations(self):
        manager, registry = load_git(
            {"repo": str(self.beta), "allow": ["README.md"]})
        row = manager.report()[0]
        self.assertEqual(row["status"], "enabled")
        for name in ("git.head", "git.tree", "git.read", "git.search",
                     "git.log", "git.diff", "git.repos", "git.status",
                     "git.files", "git.show"):
            self.assertIn(name, row["operations"])
        sha = call(registry, "git.head")["sha"]
        self.assertEqual(sha, self.beta_head)
        self.assertEqual(call(registry, "git.tree", sha=sha)["paths"], ["README.md"])
        self.assertIn("Beta only",
                      call(registry, "git.read", sha=sha, path="README.md")["text"])
        self.assertEqual(call(registry, "git.repos")["repositories"][0]["alias"], "default")
        status = call(registry, "git.status", repo="default")
        self.assertTrue(status["clean"])
        self.assertEqual(status["head"], self.beta_head)

    def test_cli_multi_repository_config_and_disable(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "git-config.json"
            config_path.write_text(json.dumps(self.config), encoding="utf-8")
            database = Path(tmp) / "never-created.sqlite"
            command = [sys.executable, "-m", "primus_gateway", "--database", str(database)]
            listed = subprocess.run(
                [*command, "--list-tools-json", "--module-config",
                 "git=@" + str(config_path)],
                capture_output=True, text=True, check=True, timeout=30)
            rows = {row["name"]: row for row in json.loads(listed.stdout)}
            self.assertTrue(rows["git.repos"])
            self.assertTrue(rows["git.status"])
            self.assertTrue(rows["git.show"])
            self.assertFalse(database.exists())
            modules = subprocess.run(
                [*command, "--list-modules-json", "--module-config",
                 "git=" + json.dumps(self.config)],
                capture_output=True, text=True, check=True, timeout=30)
            reports = {row["name"]: row for row in json.loads(modules.stdout)}
            self.assertEqual(reports["git"]["status"], "enabled")
            self.assertIn("git.repos", reports["git"]["operations"])
            disabled = subprocess.run(
                [*command, "--list-tools-json", "--module-config",
                 "git=@" + str(config_path), "--disable-module", "git"],
                capture_output=True, text=True, check=True, timeout=30)
            self.assertEqual(json.loads(disabled.stdout), [])
            conflict = subprocess.run(
                [*command, "--list-tools-json", "--repo", str(self.beta),
                 "--allow", "README.md", "--module-config",
                 "git=" + json.dumps(self.config)],
                capture_output=True, text=True, timeout=30)
            self.assertNotEqual(conflict.returncode, 0)
            self.assertIn("not both", conflict.stderr)

    def test_transport_consistency_rest_mcp_and_journal(self):
        manager, registry = load_git(self.config)
        gateway = Gateway(registry, ":memory:", "git-transport")
        self.addCleanup(gateway.close)
        expected = call(registry, "git.files", repo="alpha", path="docs")
        raw = encode({"op": "tools.call", "args": {
            "tool": "git.files", "arguments": {"repo": "alpha", "path": "docs"}}})
        self.assertEqual(gateway.handle("journal-1", raw), {"result": expected})

        token, meta = generate_token(scopes=("read",))
        rest = RestGateway(gateway, {token: meta})
        headers = {"Authorization": "Bearer " + token}
        body = json.dumps({"tool": "git.files",
                           "arguments": {"repo": "alpha", "path": "docs"}}).encode()
        status, payload = rest.handle_request(
            "POST", "/api/v1/call",
            dict(headers, **{"Idempotency-Key": "rest-1"}), body)
        self.assertEqual(status, 200)
        self.assertEqual(payload, expected)

        mcp_body = json.dumps({
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "git_files",
                       "arguments": {"repo": "alpha", "path": "docs"}},
        }).encode()
        status, payload = rest.handle_request(
            "POST", "/mcp", dict(headers, **{"Idempotency-Key": "mcp-1"}), mcp_body)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload["result"]["content"][0]["text"]), expected)

        # The read-only REST token can see and call every git operation.
        status, tools = rest.handle_request("GET", "/api/v1/tools?limit=50", headers, b"")
        self.assertEqual(status, 200)
        for name in ("git.repos", "git.status", "git.read", "git.files",
                     "git.show", "git.search", "git.log", "git.diff",
                     "git.branches", "git.tags"):
            self.assertIn(name, tools["tools"])
            self.assertTrue(registry.tools[name][1]["read_only"])


if __name__ == "__main__":
    unittest.main()
