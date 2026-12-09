import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import gitmon as g


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "repo with spaces"
        self.run_git(self.base, "init", "-q", "-b", "main", str(self.repo))
        self.run_git(self.repo, "config", "user.name", "Test")
        self.run_git(self.repo, "config", "user.email", "test@example.invalid")

    def run_git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    def status(self, repo=None):
        return g.read_status(str(repo or self.repo), 3)

    def initial_commit(self):
        (self.repo / "tracked.txt").write_text("base\n")
        self.run_git(self.repo, "add", "tracked.txt")
        self.run_git(self.repo, "commit", "-qm", "init")

    def track_remote(self):
        remote = self.base / "remote.git"
        self.run_git(self.base, "init", "-q", "--bare", str(remote))
        self.run_git(self.repo, "remote", "add", "origin", str(remote))
        self.run_git(self.repo, "push", "-qu", "origin", "main")
        return remote

    def test_unborn_and_individual_untracked_files(self):
        (self.repo / "new").mkdir()
        (self.repo / "new/a").touch()
        (self.repo / "new/b").touch()
        tokens = self.status()
        self.assertEqual(tokens["repo_untracked"], "?:2")
        self.assertEqual(tokens["repo_sync"], "No commits")
        self.assertIsNone(tokens["repo_state"])

    def test_partial_staging_counts_both_and_no_upstream(self):
        self.initial_commit()
        path = self.repo / "tracked.txt"
        path.write_text("staged\n")
        self.run_git(self.repo, "add", "tracked.txt")
        path.write_text("unstaged\n")
        (self.repo / "untracked\nfile").touch()
        tokens = self.status()
        self.assertEqual(tokens["repo_modified"], "M:1")
        self.assertEqual(tokens["repo_staged"], "S:1")
        self.assertEqual(tokens["repo_untracked"], "?:1")
        self.assertEqual(tokens["repo_sync"], "No upstream")

    def test_clean_synced_ahead_and_behind(self):
        self.initial_commit()
        remote = self.track_remote()
        tokens = self.status()
        self.assertEqual(tokens["repo_state"], "✓ Clean")
        self.assertEqual(tokens["repo_sync"], "Synced")
        self.run_git(self.repo, "commit", "--allow-empty", "-qm", "local")
        other = self.base / "other"
        self.run_git(self.base, "clone", "-q", "-b", "main", str(remote), str(other))
        self.run_git(other, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                     "commit", "--allow-empty", "-qm", "remote")
        self.run_git(other, "push", "-q", "origin", "main")
        # Local comparison deliberately cannot see an unfetched commit.
        self.assertEqual(self.status()["repo_ahead"], "↑1")
        self.assertIsNone(self.status()["repo_behind"])
        self.run_git(self.repo, "fetch", "-q")
        tokens = self.status()
        self.assertEqual((tokens["repo_ahead"], tokens["repo_behind"]), ("↑1", "↓1"))
        self.assertIsNone(tokens["repo_sync"])

    def test_rename_and_conflict(self):
        self.initial_commit()
        self.run_git(self.repo, "mv", "tracked.txt", "renamed.txt")
        self.assertEqual(self.status()["repo_staged"], "S:1")
        self.run_git(self.repo, "reset", "--hard", "-q", "HEAD")
        self.run_git(self.repo, "checkout", "-qb", "other")
        (self.repo / "tracked.txt").write_text("other\n")
        self.run_git(self.repo, "commit", "-qam", "other")
        self.run_git(self.repo, "checkout", "-q", "main")
        (self.repo / "tracked.txt").write_text("main\n")
        self.run_git(self.repo, "commit", "-qam", "main")
        result = subprocess.run(["git", "-C", str(self.repo), "merge", "other"], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        tokens = self.status()
        self.assertEqual(tokens["repo_conflicts"], "!:1")
        self.assertIsNone(tokens["repo_modified"])
        self.assertIsNone(tokens["repo_staged"])
        self.assertIsNone(tokens["repo_state"])

    def test_worktree_and_detached(self):
        self.initial_commit()
        checkout = self.base / "worktree"
        self.run_git(self.repo, "worktree", "add", "-qb", "feature", str(checkout))
        (checkout / "new").touch()
        self.assertEqual(self.status(checkout)["repo_untracked"], "?:1")
        self.assertEqual(self.status()["repo_state"], "✓ Clean")
        self.run_git(checkout, "checkout", "--detach", "-q")
        self.assertEqual(self.status(checkout)["repo_sync"], "Detached")
        self.assertEqual(g.git_root(str(checkout), 3), str(checkout))

    def test_bad_repository_and_malformed_output_never_clean(self):
        self.assertEqual(self.status(self.base)["repo_state"], "Git N/A")
        with self.assertRaises(ValueError):
            g.parse_status(b"? abc\0")
        with patch.object(g, "git", side_effect=subprocess.TimeoutExpired("git", 3)):
            self.assertEqual(self.status()["repo_state"], "Git N/A")

    def test_read_only_index(self):
        self.initial_commit()
        index = self.repo / ".git/index"
        before = (index.stat().st_mtime_ns, index.read_bytes())
        self.status()
        self.assertEqual((index.stat().st_mtime_ns, index.read_bytes()), before)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.workspaces = [{"workspace_id": "home", "label": "~"},
                           {"workspace_id": "one", "label": "repo", "worktree": {"checkout_path": "/repo"}},
                           {"workspace_id": "two", "label": "same", "worktree": {"checkout_path": "/repo"}}]
        self.panes = []
        self.reports = []
        self.diagnostic = Mock()
        self.monitor = g.GitMonitor("socket", self.rpc, "~", 15, 3, self.diagnostic)

    def rpc(self, socket, method, params=None):
        if method == "workspace.list":
            return {"workspaces": self.workspaces}
        if method == "pane.list":
            return {"panes": self.panes}
        if method == "workspace.report_metadata":
            self.reports.append(params)
            return {}
        raise AssertionError(method)

    def test_dedup_and_home_exclusion(self):
        with patch.object(g, "directory", side_effect=lambda p: p), \
             patch.object(g, "read_status", return_value=dict(g.CLEAR, repo_state="✓ Clean")) as read:
            self.monitor.cycle()
        read.assert_called_once_with("/repo", 3)
        self.assertEqual([r["workspace_id"] for r in self.reports], ["one", "two"])
        self.assertTrue(all(r["ttl_ms"] == 45000 and r["source"] == g.SOURCE for r in self.reports))
        self.assertEqual(self.monitor.published, {"one", "two"})

    def test_ambiguous_repo_and_nonrepo_clear(self):
        self.workspaces = [{"workspace_id": "one", "label": "repo", "active_tab_id": "t1"}]
        self.panes = [{"workspace_id": "one", "tab_id": "t1", "cwd": "/repo1"},
                      {"workspace_id": "one", "tab_id": "t1", "cwd": "/repo2"}]
        with patch.object(g, "directory", side_effect=lambda p: p), \
             patch.object(g, "git_root", side_effect=lambda p, _: p), \
             patch.object(g, "read_status") as read:
            self.monitor.cycle()
            read.assert_not_called()
        self.assertEqual(self.reports[-1]["tokens"]["repo_state"], "Multiple repos")
        self.panes = []
        self.monitor.cycle()
        self.assertEqual(self.reports[-1]["tokens"], g.CLEAR)
        self.assertEqual(self.monitor.published, set())

    def test_closed_workspace_and_rename_to_home(self):
        self.monitor.published = {"home", "closed"}
        self.workspaces = [{"workspace_id": "home", "label": "~"}]
        self.monitor.cycle()
        self.assertEqual(self.reports[-1]["workspace_id"], "home")
        self.assertEqual(self.reports[-1]["tokens"], g.CLEAR)
        self.assertEqual(self.monitor.published, set())

    def test_failure_reporting_does_not_skip_other_workspace(self):
        rpc = self.monitor.rpc
        def flaky(socket, method, params=None):
            if method == "workspace.report_metadata" and params["workspace_id"] == "one":
                raise RuntimeError("closed during scan")
            return rpc(socket, method, params)
        self.monitor.rpc = flaky
        with patch.object(g, "directory", side_effect=lambda p: p), \
             patch.object(g, "read_status", return_value=dict(g.CLEAR, repo_state="✓ Clean")):
            self.monitor.cycle()
        self.assertEqual(self.reports[-1]["workspace_id"], "two")
        self.diagnostic.assert_called_with("closed during scan")

    def test_worker_stops_and_clears_tokens(self):
        self.monitor.published = {"one"}
        self.monitor.stop_event.set()
        self.monitor.run()
        self.assertEqual(self.reports[-1]["tokens"], g.CLEAR)


if __name__ == "__main__":
    unittest.main()
