import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from primus_gateway import worktrees
from primus_gateway.profiles import DEFAULT, Profiles, command_args, validate_profile

PROJECT = Path(__file__).resolve().parents[1]


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@localhost",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


class WorktreesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.make_repo("repo")
        self.tree = self.base / "feature tree"
        git(self.repo, "worktree", "add", "-q", "-b", "feature/x", str(self.tree))
        (self.tree / "docs" / "note.md").write_text("from the worktree\n")
        git(self.tree, "commit", "-qam", "feature")

    def make_repo(self, name):
        repo = self.base / name
        (repo / "docs").mkdir(parents=True)
        (repo / "docs" / "note.md").write_text("from main\n")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "init")
        return repo

    def harness(self, **workspaces):
        return {"agent_harness": {"workspaces": {
            alias: {"root": str(root)} for alias, root in workspaces.items()}}}

    def test_list_includes_main_and_linked_worktrees(self):
        self.assertEqual(worktrees.list_worktrees(self.repo), [
            {"path": str(self.repo), "branch": "main"},
            {"path": str(self.tree), "branch": "feature/x"}])

    def test_branch_or_folder_moves_the_repo_and_every_checkout_of_it(self):
        plain = self.base / "notes"
        plain.mkdir()
        config = self.harness(project=self.repo, docs=self.repo / "docs", notes=plain)
        config["agent_harness"]["workspaces"]["project"]["tasks"] = {"worktrees": "x", "base": "main"}
        config["git"] = {"repositories": {"project": {"path": str(self.repo), "allow": ["*"]}}}
        for selector in ("feature/x", str(self.tree)):
            repo_root, moved = worktrees.apply([selector], self.repo, config)
            self.assertEqual(repo_root, self.tree)
            spaces = moved["agent_harness"]["workspaces"]
            self.assertEqual(spaces["project"]["root"], str(self.tree))
            self.assertEqual(spaces["project"]["tasks"]["base"], "HEAD")
            self.assertEqual(spaces["docs"]["root"], str(self.tree / "docs"))
            self.assertEqual(spaces["notes"]["root"], str(plain))
            self.assertEqual(moved["git"]["repositories"]["project"]["path"], str(self.tree))
        self.assertEqual(config["agent_harness"]["workspaces"]["project"]["root"], str(self.repo))

    def test_alias_moves_only_that_checkout(self):
        other = self.make_repo("other")
        config = self.harness(project=self.repo, other=other)
        with self.assertRaisesRegex(ValueError, "several repositories"):
            worktrees.apply(["feature/x"], None, config)
        _, moved = worktrees.apply(["project=feature/x"], None, config)
        spaces = moved["agent_harness"]["workspaces"]
        self.assertEqual(spaces["project"]["root"], str(self.tree))
        self.assertEqual(spaces["other"]["root"], str(other))

    def test_unusable_selections_are_refused(self):
        plain = self.base / "notes"
        plain.mkdir()
        config = self.harness(project=self.repo, notes=plain)
        for selectors, message in ((["nope"], "no single worktree"),
                                   ([str(plain)], "no single worktree"),
                                   (["ghost=main"], "unknown"),
                                   (["notes=main"], "not a Git checkout"),
                                   (["main", "feature/x"], "use one"),
                                   (["main", "project=main"], "use one"),
                                   (["project=main", "project=main"], "duplicate")):
            with self.subTest(selectors=selectors), self.assertRaisesRegex(ValueError, message):
                worktrees.apply(selectors, None, config)
        with self.assertRaisesRegex(ValueError, "needs --repo"):
            worktrees.apply(["main"], None, {})

    def call(self, *options, request):
        done = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--database", str(self.base / "rpc.db"), *options],
            input="REQUEST-r1: " + json.dumps(request) + "\n", cwd=PROJECT,
            capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_cli_serves_the_selected_worktree_with_its_own_journal_channel(self):
        config = "agent_harness=" + json.dumps(self.harness(project=self.repo)["agent_harness"])
        request = {"op": "tools.call", "args": {
            "tool": "agent.read", "arguments": {"workspace": "project", "path": "docs/note.md"}}}
        self.assertIn("from main", self.call("--module-config", config, request=request))
        self.assertIn("from the worktree", self.call(
            "--module-config", config, "--worktree", "feature/x", request=request))
        request = {"op": "tools.call", "args": {"tool": "git.head", "arguments": {}}}
        head = subprocess.check_output(["git", "-C", str(self.tree), "rev-parse", "HEAD"], text=True)
        self.assertIn(head.strip(), self.call(
            "--repo", str(self.repo), "--allow", "docs/*", "--worktree", "feature/x", request=request))

    def test_profile_keeps_its_own_worktree(self):
        credential = self.base / "client.json"
        credential.write_text("{}")
        store = Profiles(self.base / "profiles")
        profile = dict(DEFAULT, name="main", mailbox="sheet1", credential=str(credential),
                       repo=str(self.repo), allow=["docs/*"])
        old = dict(profile)
        del old["worktree"]  # profiles saved before this field existed
        store.save(old)
        second = store.save(dict(profile, name="feature", mailbox="sheet2", worktree=str(self.tree)))
        args = command_args(second, store.runtime("feature"))
        self.assertIn("--worktree=" + str(self.tree), args)
        self.assertNotIn("--worktree", " ".join(command_args(store.load("main"), store.runtime("main"))))
        with self.assertRaisesRegex(ValueError, "fresh mailbox"):
            store.save(dict(profile, worktree=str(self.tree)))
        git(self.repo, "worktree", "remove", str(self.tree))
        self.assertEqual(store.load("feature")["worktree"], str(self.tree))
        for changed in (dict(profile, worktree="relative"),
                        dict(profile, repo="", allow=[], worktree=str(self.base))):
            with self.assertRaises(ValueError):
                validate_profile(changed)


if __name__ == "__main__":
    unittest.main()
