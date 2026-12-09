import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import gitfetch as f
import gitmon as g
import test_gitmon


class FetchRepositoryTests(unittest.TestCase):
    setUp = test_gitmon.RepositoryTests.setUp
    run_git = test_gitmon.RepositoryTests.run_git
    initial_commit = test_gitmon.RepositoryTests.initial_commit
    track_remote = test_gitmon.RepositoryTests.track_remote
    status = test_gitmon.RepositoryTests.status

    def test_fetch_detects_remote_change_without_touching_local_code(self):
        self.initial_commit()
        remote = self.track_remote()
        other = self.base / "other"
        self.run_git(self.base, "clone", "-q", "-b", "main", str(remote), str(other))
        (other / "remote.txt").write_text("new remote content\n")
        self.run_git(other, "add", "remote.txt")
        self.run_git(other, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "remote")
        self.run_git(other, "tag", "remote-tag")
        self.run_git(other, "push", "-q", "origin", "main", "remote-tag")
        path = self.repo / "tracked.txt"
        path.write_text("staged\n")
        self.run_git(self.repo, "add", "tracked.txt")
        path.write_text("unstaged\n")
        before = {p: (self.repo / p).read_bytes() for p in (".git/HEAD", ".git/index", "tracked.txt")}
        head = self.run_git(self.repo, "rev-parse", "HEAD")
        fetch_head = self.repo / ".git/FETCH_HEAD"
        fetch_head.write_text("preserve existing FETCH_HEAD\n")
        self.assertIsNone(self.status()["repo_behind"])
        self.assertEqual(f.fetch_repo(str(self.repo), g.git, 3, 5, lambda: False), "ok")
        self.assertEqual(self.status()["repo_behind"], "↓1")
        self.assertEqual(self.status()["repo_modified"], "M:1")
        self.assertEqual(self.status()["repo_staged"], "S:1")
        self.assertEqual(self.run_git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual({p: (self.repo / p).read_bytes() for p in before}, before)
        self.assertEqual(fetch_head.read_text(), "preserve existing FETCH_HEAD\n")
        self.assertFalse((self.repo / "remote.txt").exists())
        self.assertEqual(self.run_git(self.repo, "tag"), b"")

    def test_common_dir_deduplicates_linked_worktree(self):
        self.initial_commit()
        wt = self.base / "wt"
        self.run_git(self.repo, "worktree", "add", "-qb", "feature", str(wt))
        self.assertEqual(f.common_dir(str(self.repo), g.git, 3), f.common_dir(str(wt), g.git, 3))
        worker = f.AutoFetcher(g.git, 3, 300, 15)
        worker.update([str(self.repo), str(wt)])
        with patch.object(f, "fetch_repo", return_value="ok") as fetch:
            worker.scan()
            worker.scan()
            fetch.assert_called_once()
        self.assertEqual(worker.outcome(str(wt)), "ok")

    def test_unsafe_refspec_rejected_and_no_remote(self):
        self.initial_commit()
        self.assertEqual(f.fetch_repo(str(self.repo), g.git, 3, 5, lambda: False), "no remote")
        self.track_remote()
        self.run_git(self.repo, "config", "--add", "remote.origin.fetch", "+refs/heads/main:refs/heads/local")
        with patch.object(f, "fetch_remote") as fetch:
            self.assertEqual(f.fetch_repo(str(self.repo), g.git, 3, 5, lambda: False), "failed")
            fetch.assert_not_called()

    def test_unreachable_remote(self):
        self.initial_commit()
        self.track_remote()
        self.run_git(self.repo, "remote", "set-url", "origin", str(self.base / "missing.git"))
        self.assertEqual(f.fetch_repo(str(self.repo), g.git, 3, 5, lambda: False), "failed")


class FetchWorkerTests(unittest.TestCase):
    def test_interval_failure_retry_and_removed_workspace(self):
        worker = f.AutoFetcher(Mock(), 3, 300, 15)
        worker.update(["/a", "/b"])
        with patch.object(f, "common_dir", return_value="/common"), \
             patch.object(f, "fetch_repo", side_effect=["timeout", "ok"]) as fetch, \
             patch.object(f.time, "monotonic", return_value=100) as clock:
            worker.scan()
            self.assertEqual(worker.outcome("/a"), "timeout")
            clock.return_value = 399
            worker.scan()
            fetch.assert_called_once()
            clock.return_value = 400
            worker.scan()
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(worker.outcome("/b"), "ok")
            worker.update([])
            worker.scan()
            self.assertIsNone(worker.outcome("/a"))
            self.assertEqual(worker.due, {})

    def test_negative_refspec_supported(self):
        self.assertEqual(f.tracking_refspecs(b"+refs/heads/*:refs/remotes/origin/*\0^refs/heads/private/*\0"),
                         ["+refs/heads/*:refs/remotes/origin/*", "^refs/heads/private/*"])
        for raw in (b"refs/heads/main\0", b"refs/tags/*:refs/tags/*\0", b"^refs/heads/a\0"):
            with self.assertRaises(ValueError):
                f.tracking_refspecs(raw)

    def test_timeout_terminates_fetch_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "git"
            fake.write_text("#!/bin/sh\nsleep 60 &\nwait\n")
            fake.chmod(0o700)
            with patch.dict(os.environ, PATH=tmp + ":" + os.environ["PATH"]):
                start = time.monotonic()
                self.assertEqual(f.fetch_remote(tmp, "origin", ["refs/heads/main:refs/remotes/origin/main"], 0.2, lambda: False), "timeout")
                self.assertLess(time.monotonic() - start, 2)

    def test_cancel_terminates_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "git"
            fake.write_text("#!/bin/sh\nsleep 60 &\nwait\n")
            fake.chmod(0o700)
            with patch.dict(os.environ, PATH=tmp + ":" + os.environ["PATH"]):
                start = time.monotonic()
                self.assertEqual(f.fetch_remote(tmp, "origin", ["refs/heads/main:refs/remotes/origin/main"], 15,
                                                lambda: time.monotonic() - start > 0.15), "cancelled")
                self.assertLess(time.monotonic() - start, 2)

    def test_monitor_opt_in_and_fetch_failure_label(self):
        rpc = Mock(side_effect=[{"workspaces": [{"workspace_id": "one", "label": "repo", "worktree": {"checkout_path": "/repo"}}]}, {}])
        self.assertIsNone(g.GitMonitor("socket", rpc, "~", 15, 3).fetcher)
        monitor = g.GitMonitor("socket", rpc, "~", 15, 3, auto_fetch=True)
        monitor.fetcher.results["/repo"] = "failed"
        with patch.object(g, "directory", side_effect=lambda p: p), \
             patch.object(g, "read_status", return_value=dict(g.CLEAR, repo_state="✓ Clean", repo_sync="Synced")):
            monitor.cycle()
        tokens = rpc.call_args.args[2]["tokens"]
        self.assertEqual(tokens["repo_sync"], "Fetch failed")
        self.assertEqual(tokens["repo_state"], "✓ Clean")
        self.assertEqual(monitor.fetcher.snapshot(), {"/repo"})


if __name__ == "__main__":
    unittest.main()
