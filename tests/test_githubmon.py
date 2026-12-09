import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import githubmon as h
import gitmon as g


def response(pr=3, issues=7):
    return json.dumps({"data": {"repository": {"pullRequests": {"totalCount": pr},
                                               "issues": {"totalCount": issues}}}})


class GithubTests(unittest.TestCase):
    def test_remote_urls(self):
        for url in ("git@github.com:Owner/Repo.git", "https://github.com/Owner/Repo.git",
                    "ssh://git@ssh.github.com:443/Owner/Repo.git", "https://token@github.com/Owner/Repo"):
            self.assertEqual(h.github_slug(url), ("owner", "repo"))
        for url in ("https://github.com.evil/owner/repo", "git@gitlab.com:owner/repo.git",
                    "https://github.com/owner/../repo", "https://github.com/owner/repo?x=y", "/tmp/repo"):
            self.assertIsNone(h.github_slug(url))

    def test_origin_preferred_and_ambiguous_remotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                subprocess.run(["git", "-C", tmp, *args], check=True, capture_output=True)
            git("init", "-q")
            git("remote", "add", "origin", "git@github.com:Owner/Fork.git")
            git("remote", "add", "upstream", "https://github.com/Owner/Main.git")
            self.assertEqual(h.resolve_repo(tmp, g.git, 3), ("owner", "fork"))
            git("remote", "set-url", "origin", "https://gitlab.com/owner/repo.git")
            self.assertEqual(h.resolve_repo(tmp, g.git, 3), ("owner", "main"))
            git("remote", "add", "other", "https://github.com/Owner/Other.git")
            with self.assertRaises(ValueError):
                h.resolve_repo(tmp, g.git, 3)

    def test_counts_include_zero_and_api_errors_never_zero(self):
        self.assertEqual(h.parse_counts(response(0, 0)), dict(h.CLEAR, repo_prs="PR:0", repo_issues="I:0"))
        for raw in ('{"errors":[{}]}', response(-1, 2), response(True, 2), '{"data":{"repository":null}}'):
            with self.assertRaises((ValueError, TypeError, KeyError)):
                h.parse_counts(raw)

    def test_cli_invocation_and_missing_cli(self):
        with patch.object(h.shutil, "which", return_value=None):
            self.assertEqual(h.read_counts(("owner", "repo"), 1, lambda: False)["repo_github_state"], "GH: no gh")
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "gh"
            exe.write_text("#!/bin/sh\nprintf '%s\\n' '" + response() + "'\n")
            exe.chmod(0o700)
            with patch.object(h.shutil, "which", return_value=str(exe)):
                self.assertEqual(h.read_counts(("owner", "repo"), 1, lambda: False),
                                 dict(h.CLEAR, repo_prs="PR:3", repo_issues="I:7"))
                exe.write_text("#!/bin/sh\nexit 1\n")
                self.assertEqual(h.read_counts(("owner", "repo"), 1, lambda: False)["repo_github_state"], "GH: N/A")

    def test_timeout_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "gh"
            exe.write_text("#!/bin/sh\nsleep 60 &\nwait\n")
            exe.chmod(0o700)
            with patch.object(h.shutil, "which", return_value=str(exe)):
                started = time.monotonic()
                self.assertEqual(h.read_counts(("owner", "repo"), .2, lambda: False)["repo_github_state"], "GH: timeout")
                self.assertLess(time.monotonic() - started, 2)
                started = time.monotonic()
                self.assertEqual(h.read_counts(("owner", "repo"), 10, lambda: time.monotonic() - started > .15), h.CLEAR)

    def test_dedup_by_slug_and_refresh_interval(self):
        monitor = h.GithubMonitor(Mock(), 3, 300, 10)
        monitor.update(["/a", "/b"])
        with patch.object(h, "resolve_repo", return_value=("owner", "repo")), \
             patch.object(h, "read_counts", side_effect=[h.parse_counts(response()), h.parse_counts(response(1, 2))]) as read, \
             patch.object(h.time, "monotonic", return_value=100) as clock:
            monitor.scan()
            monitor.scan()
            read.assert_called_once()
            self.assertEqual(monitor.outcome("/a")["repo_prs"], "PR:3")
            self.assertEqual(monitor.outcome("/b")["repo_issues"], "I:7")
            clock.return_value = 400
            monitor.scan()
            self.assertEqual(read.call_count, 2)
            self.assertEqual(monitor.outcome("/b")["repo_prs"], "PR:1")
            monitor.update([])
            monitor.scan()
            self.assertEqual(monitor.outcome("/a"), h.CLEAR)
            self.assertFalse(monitor.cache)

    def test_gitmon_integration_and_clear(self):
        rpc = Mock(side_effect=[{"workspaces": [{"workspace_id": "one", "label": "repo", "worktree": {"checkout_path": "/repo"}}]}, {}])
        self.assertIsNone(g.GitMonitor("socket", rpc, "~", 15, 3).github)
        monitor = g.GitMonitor("socket", rpc, "~", 15, 3, github_enabled=True)
        self.assertIsNone(monitor.fetcher)
        monitor.github.results["/repo"] = h.parse_counts(response())
        with patch.object(g, "directory", side_effect=lambda p: p), \
             patch.object(g, "read_status", return_value=dict(g.CLEAR, repo_state="\u2713 Clean")):
            monitor.cycle()
        tokens = rpc.call_args.args[2]["tokens"]
        self.assertEqual(tokens["repo_prs"], "PR:3")
        self.assertEqual(tokens["repo_issues"], "I:7")
        self.assertEqual(tokens["repo_state"], "\u2713 Clean")
        self.assertLessEqual(len(tokens), 16)
        self.assertEqual(monitor.github.roots, {"/repo"})


if __name__ == "__main__":
    unittest.main()
